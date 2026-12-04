"""Flask CLI commands: seeding, accounts, queue housekeeping and retention.

Run with `flask <command>`; see `flask --help` for the list.
"""
import click

from app.extensions import db


def _delete_tokens(token_ids):
    """Delete tokens and every row that references them (FK-safe)."""
    from app.models import AuditLog, QueueToken, SatisfactionRating, SmsLog
    if not token_ids:
        return 0
    for model in (SmsLog, SatisfactionRating):
        model.query.filter(model.token_id.in_(token_ids)).delete(synchronize_session=False)
    AuditLog.query.filter(AuditLog.token_id.in_(token_ids)).update(
        {"token_id": None}, synchronize_session=False)
    return QueueToken.query.filter(QueueToken.id.in_(token_ids)).delete(
        synchronize_session=False)


def register_cli(app):
    hospital_services = [
        ("G", "General OPD", "G", 10, ["opd"]),
        ("S", "Specialist Consultation", "S", 15,
         ["opd", "dentist", "cardiologists", "dermatologists"]),
        ("L", "Laboratory", "L", 8, ["pharmacy"]),
        ("R", "Radiology", "R", 12, ["pharmacy"]),
        ("P", "Pharmacy", "P", 6, ["pharmacy"]),
        ("B", "Billing / Cashier", "B", 5, ["opd", "pharmacy"]),
    ]

    @app.cli.command("seed-db")
    def seed_db():
        """Seed hospital services (run `flask db upgrade` first)."""
        from app.models import ServiceType

        with app.app_context():
            db.session.remove()
            if app.config.get("TESTING"):
                db.create_all()
                db.session.commit()
            else:
                # create_all() on a real database builds tables from the current
                # models without recording an Alembic revision, leaving a schema
                # that `flask db upgrade` can neither stamp nor migrate.
                inspector = db.inspect(db.engine)
                migrated = "alembic_version" in inspector.get_table_names() and \
                    db.session.execute(db.text("SELECT 1 FROM alembic_version")).first()
                if not migrated:
                    raise click.ClickException(
                        "The database schema is not migrated. Run `flask db upgrade` first."
                    )

            added = 0
            for code, name, prefix, avg_service_min, allowed_roles in hospital_services:
                if not ServiceType.query.filter_by(code=code).first():
                    db.session.add(ServiceType(
                        code=code,
                        name=name,
                        prefix=prefix,
                        avg_service_min=avg_service_min,
                        allowed_roles=allowed_roles,
                    ))
                    added += 1

            ServiceType.query.filter(
                ServiceType.code.in_(["AO", "AC", "FD", "LN", "OT"])
            ).update({"is_active": False}, synchronize_session=False)
            db.session.commit()
            click.echo(f"Service types seeded ({added} added).")

    @app.cli.command("create-admin")
    @click.option("--employee-id", prompt="Employee ID")
    @click.option("--name",        prompt="Full name")
    @click.option("--email",       prompt="Email")
    @click.option("--password",    prompt="Password", hide_input=True, confirmation_prompt=True)
    def create_admin(employee_id, name, email, password):
        """Create an admin user."""
        from app.models import User, UserRole
        from app.utils.validators import validate_password
        email = email.strip().lower()
        error = validate_password(password)
        if error:
            raise click.ClickException(error)
        if User.query.filter((User.email == email) | (User.employee_id == employee_id)).first():
            click.echo(f"User {email} or employee ID {employee_id} already exists.")
            return
        u = User(
            employee_id=employee_id, full_name=name,
            email=email, role=UserRole.ADMIN, branch_id=None,
        )
        u.set_password(password)
        db.session.add(u)
        db.session.commit()
        click.echo(f"Admin user '{name}' ({email}) created successfully.")

    @app.cli.command("reset-password")
    @click.option("--email",    prompt="Email")
    @click.option("--password", prompt="New password", hide_input=True, confirmation_prompt=True)
    def reset_password(email, password):
        """Set a user's password and re-activate the account (server access only)."""
        from app.models import User
        from app.utils.validators import validate_password
        from app.services.audit_service import AuditService
        email = email.strip().lower()
        error = validate_password(password)
        if error:
            raise click.ClickException(error)
        user = User.query.filter_by(email=email).first()
        if not user:
            raise click.ClickException(f"No user with email {email}.")
        user.set_password(password)
        user.is_active = True
        user.must_change_password = False
        db.session.commit()
        AuditService.log(user_id=user.id, action="password_reset_cli",
                         payload={"email": email})
        click.echo(f"Password reset for {user.full_name} ({email}, {user.role.value}).")

    @app.cli.command("list-admins")
    def list_admins():
        """List admin accounts, to find the email to reset."""
        from app.models import User, UserRole
        admins = User.query.filter_by(role=UserRole.ADMIN).order_by(User.id).all()
        if not admins:
            click.echo("No admin accounts. Run `flask create-admin`.")
        for u in admins:
            state = "active" if u.is_active else "INACTIVE"
            click.echo(f"{u.email}\t{u.full_name}\t{state}")

    @app.cli.command("reset-queue")
    @click.option("--branch", default=None, help="Branch code (omit for all)")
    @click.option("--confirm", is_flag=True, help="Confirm deleting today's tokens.")
    def reset_queue(branch, confirm):
        """Delete today's queue (testing only)."""
        from app.models import Branch, QueueToken
        from app.utils.timeutil import local_today
        if not confirm:
            raise click.ClickException("This deletes today's tokens. Re-run with --confirm.")
        q = QueueToken.query.filter_by(queue_date=local_today())
        if branch:
            b = Branch.query.filter_by(code=branch.upper()).first()
            if not b:
                raise click.ClickException(f"Unknown branch {branch}")
            q = q.filter_by(branch_id=b.id)
        token_ids = [token_id for (token_id,) in q.with_entities(QueueToken.id)]
        count = _delete_tokens(token_ids)
        db.session.commit()
        click.echo(f"Deleted {count} tokens for today.")

    @app.cli.command("close-day")
    def close_day():
        """Close previous days' queues. Run daily from cron after midnight."""
        from app.models import AuditLog, QueueToken, TokenStatus
        from app.utils.timeutil import local_today, utcnow
        cutoff = local_today()
        skipped = QueueToken.query.filter(
            QueueToken.queue_date < cutoff,
            QueueToken.status == TokenStatus.WAITING,
        ).update({"status": TokenStatus.SKIPPED}, synchronize_session=False)
        no_show = QueueToken.query.filter(
            QueueToken.queue_date < cutoff,
            QueueToken.status.in_([TokenStatus.CALLED, TokenStatus.SERVING]),
        ).update({"status": TokenStatus.NO_SHOW, "completed_at": utcnow()},
                 synchronize_session=False)
        if skipped or no_show:
            db.session.add(AuditLog(action="close_day", payload={
                "before": cutoff.isoformat(), "skipped": skipped, "no_show": no_show}))
        db.session.commit()
        click.echo(f"Closed queues before {cutoff}: {skipped} skipped, {no_show} no-show.")

    @app.cli.command("retry-sms")
    @click.option("--max-age", default=10, show_default=True,
                  help="Only retry failures newer than this many minutes.")
    def retry_sms(max_age):
        """Re-send recently failed SMS. Run every few minutes from cron."""
        from app.services.sms_service import SmsService
        attempted, sent = SmsService.retry_failed(max_age_minutes=max_age)
        click.echo(f"Retried {attempted} failed SMS; {sent} sent.")

    @app.cli.command("send-test-sms")
    @click.argument("mobile")
    def send_test_sms(mobile):
        """Send one SMS now and print the gateway's answer (diagnostics)."""
        from app.services.sms_service import SmsService
        from app.utils.validators import mask_mobile, normalise_mobile
        provider = app.config.get("SMS_PROVIDER")
        click.echo(f"SMS_PROVIDER={provider}")
        if provider == "textlk":
            click.echo(f"TEXTLK_SENDER_ID={app.config.get('TEXTLK_SENDER_ID')}")
            click.echo("TEXTLK_API_TOKEN is " +
                       ("set" if app.config.get("TEXTLK_API_TOKEN") else "NOT set"))
        if provider == "mock":
            click.echo("Provider is mock: nothing will be sent. Set SMS_PROVIDER in .env.")
        try:
            number = normalise_mobile(mobile)
            result = SmsService._dispatch(
                number, f"{SmsService.BRAND}: SMS test message. Please ignore.")
        except Exception as exc:
            raise click.ClickException(f"SMS FAILED: {exc}")
        click.echo(f"SMS accepted for {mask_mobile(number)}: {result}")

    @app.cli.command("purge-patients")
    @click.option("--older-than", "older_than", type=int, required=True,
                  help="Delete patients with no visit in this many days.")
    @click.option("--confirm", is_flag=True)
    def purge_patients(older_than, confirm):
        """Delete patient records past the retention period."""
        from datetime import timedelta
        from sqlalchemy import func
        from app.models import (AppointmentRequest, AppointmentStatus, AuditLog,
                                Customer, QueueToken)
        from app.utils.timeutil import local_today
        if older_than < 30:
            raise click.ClickException("--older-than must be at least 30 days")
        cutoff = local_today() - timedelta(days=older_than)
        last_visit = (db.session.query(QueueToken.customer_id,
                                       func.max(QueueToken.queue_date).label("last"))
                      .group_by(QueueToken.customer_id).subquery())
        candidates = (db.session.query(Customer.id)
                      .outerjoin(last_visit, last_visit.c.customer_id == Customer.id)
                      .filter(db.or_(last_visit.c.last < cutoff,
                                     db.and_(last_visit.c.last.is_(None),
                                             func.date(Customer.created_at) < cutoff)))
                      .all())
        customer_ids = [cid for (cid,) in candidates]
        # Closed requests from people who never became patients age out too.
        stale_requests = AppointmentRequest.query.filter(
            AppointmentRequest.customer_id.is_(None),
            AppointmentRequest.status.in_((AppointmentStatus.REJECTED,
                                           AppointmentStatus.DONE)),
            func.date(AppointmentRequest.created_at) < cutoff,
        )
        if not confirm:
            click.echo(f"{len(customer_ids)} patient(s) and {stale_requests.count()} old "
                       "appointment request(s) would be deleted. Re-run with --confirm.")
            return
        if customer_ids:
            token_ids = [t for (t,) in db.session.query(QueueToken.id)
                         .filter(QueueToken.customer_id.in_(customer_ids))]
            _delete_tokens(token_ids)
            mobiles = [m for (m,) in db.session.query(Customer.mobile)
                       .filter(Customer.id.in_(customer_ids))]
            AppointmentRequest.query.filter(db.or_(
                AppointmentRequest.customer_id.in_(customer_ids),
                AppointmentRequest.mobile.in_(mobiles),
            )).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(customer_ids)).delete(
                synchronize_session=False)
            db.session.add(AuditLog(action="purge_patients", payload={
                "older_than_days": older_than, "deleted": len(customer_ids)}))
        stale_requests.delete(synchronize_session=False)
        db.session.commit()
        click.echo(f"Deleted {len(customer_ids)} patient(s) with no visit since {cutoff}.")

    @app.cli.command("clean-data")
    @click.option("--confirm", is_flag=True, help="Confirm permanent deletion of non-admin data.")
    def clean_data(confirm):
        """Delete all application data except Admin accounts; locations are removed too."""
        if not confirm:
            raise click.ClickException(
                "This permanently deletes all non-admin data. Re-run with --confirm."
            )

        from app.models import (
            AppointmentRequest, AuditLog, Branch, Counter, Customer,
            QueueToken, SatisfactionRating, ServiceType, SmsLog, User, UserRole,
        )
        from app.models.user import user_services

        with app.app_context():
            retained_admins = User.query.filter_by(role=UserRole.ADMIN).count()
            # Children before parents so foreign keys hold on every database.
            for model in (
                SatisfactionRating, SmsLog, AuditLog, AppointmentRequest,
                QueueToken, Counter, Customer,
            ):
                db.session.query(model).delete(synchronize_session=False)

            db.session.execute(user_services.delete())
            User.query.filter_by(role=UserRole.ADMIN).update(
                {"branch_id": None}, synchronize_session=False
            )
            User.query.filter(User.role != UserRole.ADMIN).delete(
                synchronize_session=False
            )
            db.session.query(ServiceType).delete(synchronize_session=False)
            db.session.query(Branch).delete(synchronize_session=False)
            db.session.commit()
            click.echo(
                f"Data cleaned. Kept {retained_admins} Admin account(s); "
                "removed all other records, including locations and services."
            )
