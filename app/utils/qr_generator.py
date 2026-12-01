"""The single hospital-wide QR code.

It always opens the appointment form, where the patient picks the location,
so adding or editing a location never changes the printed code.
"""
import base64
import io

import qrcode
from flask import current_app, request, url_for


def hospital_qr_payload() -> str:
    """Public URL encoded in the QR code."""
    base = current_app.config.get("BASE_URL") or request.url_root
    return base.rstrip("/") + url_for("customer.patient_form", request_type="appointment")


def hospital_qr_data_uri() -> str:
    """The QR code as an inline PNG; nothing is written to disk."""
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_H,
                       box_size=10, border=4)
    qr.add_data(hospital_qr_payload())
    qr.make(fit=True)
    buffer = io.BytesIO()
    qr.make_image(fill_color="#c80000", back_color="white").save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
