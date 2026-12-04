from flask import render_template, redirect, url_for
from app.views import customer_bp
from app.models import Branch, ServiceType, QueueToken, TokenStatus
from app.services.queue_service import QueueService


@customer_bp.route("/register/", defaults={"request_type": "queue"})
@customer_bp.route("/register/<string:branch_code>", defaults={"request_type": "queue"})
@customer_bp.route("/appointments/", defaults={"request_type": "appointment"})
@customer_bp.route("/appointments/<string:branch_code>", defaults={"request_type": "appointment"})
def patient_form(request_type, branch_code=None):
    """The one public form: join today's queue or request an appointment.

    The URL only decides which option and location start out selected.
    """
    branches = (Branch.query.filter_by(is_active=True)
                .order_by(Branch.name).all())
    selected = None
    if branch_code:
        selected = Branch.query.filter_by(code=branch_code.upper(), is_active=True).first_or_404()
    elif len(branches) == 1:
        selected = branches[0]
    services = ServiceType.query.filter_by(is_active=True).order_by(ServiceType.name).all()
    return render_template(
        "customer/register.html",
        branches=branches,
        selected=selected,
        services=services,
        request_type=request_type,
    )


@customer_bp.route("/register/token/<string:token_ref>")
def token_page(token_ref):
    # Public page: addressed by an unguessable reference, never the
    # sequential database id.
    token = QueueToken.query.filter_by(public_ref=token_ref).first_or_404()
    # A referred patient's earlier link leads to their current ticket.
    if token.transferred_to:
        while token.transferred_to:
            token = token.transferred_to
        return redirect(url_for("customer.token_page", token_ref=token.public_ref))
    # Only a waiting ticket has a place in the queue.
    position  = (QueueService.get_position(token)
                 if token.status == TokenStatus.WAITING else 0)
    mobile    = token.customer.mobile
    # Reveal only the last two digits of the mobile number.
    masked    = "•" * max(0, len(mobile) - 2) + mobile[-2:]
    return render_template("customer/token.html",
        token_ref=token.public_ref,
        token_number=token.token_number,
        service_name=token.service_type.name,
        department_name=token.service_type.department_name,
        branch_name=token.branch.name,
        mobile_masked=masked,
        referred_from=(token.transferred_from.service_type.name
                       if token.transferred_from else None),
        position=position,
        estimated_wait=QueueService.estimate_wait(token, position),
        is_priority=token.is_priority,
        priority_reason=token.priority_reason.value.title() if token.is_priority else "",
        priority_requested=(token.priority_requested.value.title()
                            if token.priority_requested and not token.is_priority else ""),
    )
