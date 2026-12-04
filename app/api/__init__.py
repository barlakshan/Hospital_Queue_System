from flask import Blueprint, request

auth_bp    = Blueprint("auth_api",    __name__, url_prefix="/api/auth")
queue_bp   = Blueprint("queue_api",   __name__, url_prefix="/api/queue")
admin_bp   = Blueprint("admin_api",   __name__, url_prefix="/api/admin")
manager_bp = Blueprint("manager_api", __name__, url_prefix="/api/manager")


def json_object():
    """The request's JSON body if it is an object, else None."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


from app.api import auth, queue, admin, manager  # noqa: E402, F401
