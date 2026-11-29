"""Input validation shared by the JSON APIs and the HTML views."""
import re
import unicodedata

BRANCH_CODE_RE = re.compile(r"[A-Z0-9_-]{2,10}")

# Codes that would collide with top-level URL segments (the short display
# URL is /<branch_code>).
RESERVED_BRANCH_CODES = frozenset({
    "ADMIN", "API", "AUTH", "DISPLAY", "MANAGER", "OFFICER", "REGISTER",
    "APPOINTMENTS", "STATIC", "HEALTHZ", "LOGIN", "LOGOUT", "SOCKET_IO",
})

# Loose pre-check before normalisation: digits, spaces, dashes, brackets, +.
MOBILE_INPUT_RE = re.compile(r"\+?[0-9][0-9 \-()]{7,20}")


# Punctuation that occurs in names, plus the joiners Sinhala and Tamil need.
_NAME_PUNCTUATION = frozenset(" .'-\u2019\u200c\u200d")
_PHONE_RE = re.compile(r"[0-9+()\- ]*")


def clean_person_name(value: str) -> str:
    """Normalise a name typed on a public form, or raise ValueError.

    The name is copied into SMS sent from the hospital's sender ID to whatever
    number was entered, so links, phone numbers and free text must not fit:
    letters and a little punctuation only.
    """
    # "evil.com" becomes "evil. com", which phones don't turn into a link.
    name = " ".join(str(value or "").replace(".", ". ").split())
    if not 2 <= len(name) <= 120:
        raise ValueError("Full name must be 2-120 characters")
    if any(unicodedata.category(c)[0] not in "LM" and c not in _NAME_PUNCTUATION
           for c in name):
        raise ValueError("Full name may contain only letters, spaces, '.', '-' and apostrophes")
    return name


def same_person(first: str, second: str) -> bool:
    """Whether two typed names refer to the same visit holder."""
    def key(name):
        return " ".join(str(name or "").replace(".", " ").split()).casefold()
    return key(first) == key(second)


def validate_branch_fields(fields: dict) -> str | None:
    """Check the optional text fields of a location against their columns."""
    limits = {"name": 120, "address": 500, "city": 80, "phone": 20}
    for field, limit in limits.items():
        value = fields.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            return f"{field} must be a string"
        if len(value) > limit:
            return f"{field.title()} must be {limit} characters or fewer"
    if not _PHONE_RE.fullmatch(fields.get("phone") or ""):
        return "Phone may contain only digits, spaces, '+', '-' and brackets"
    return None


def validate_branch_code(code: str) -> str | None:
    """Return an error message, or None if the code is acceptable."""
    if not BRANCH_CODE_RE.fullmatch(code or ""):
        return "Location code must be 2-10 letters, digits, '-' or '_'"
    if code in RESERVED_BRANCH_CODES:
        return f"'{code}' is reserved; choose another location code"
    return None


def validate_password(password) -> str | None:
    """Return an error message if the password is too weak, else None."""
    if not isinstance(password, str) or len(password) < 8:
        return "Password must be at least 8 characters"
    if len(password) > 128:
        return "Password must be 128 characters or fewer"
    return None


def normalise_mobile(mobile: str) -> str:
    """Return E.164 (+94XXXXXXXXX for Sri Lanka) or raise ValueError.

    Accepted inputs: 0771234567, 771234567, 94771234567, +94771234567,
    0094771234567, with optional spaces, dashes or brackets. Any other
    international number must be given with + or 00.
    """
    m = re.sub(r"[\s\-()]", "", mobile or "")
    if m.startswith("00"):
        m = "+" + m[2:]
    if m.startswith("+"):
        digits = m[1:]
    elif m.startswith("94") and len(m) == 11:
        digits = m
    elif m.startswith("0") and len(m) == 10:
        digits = "94" + m[1:]
    elif len(m) == 9 and m[0] == "7":          # local mobile without trunk 0
        digits = "94" + m
    else:
        raise ValueError("Unrecognised phone number")
    if not re.fullmatch(r"[1-9][0-9]{8,14}", digits):
        raise ValueError("Unrecognised phone number")
    if digits.startswith("94") and len(digits) != 11:
        raise ValueError("Sri Lankan numbers have 9 digits after +94")
    return "+" + digits


def mask_mobile(mobile) -> str:
    """For logs: keep the country code and the last two digits."""
    if not mobile:
        return str(mobile)
    mobile = str(mobile)
    return f"{mobile[:3]}•••{mobile[-2:]}"
