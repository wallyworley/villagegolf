"""
Transactional email helpers backed by the MailerSend Email API.
"""

import json
import logging
import os
import ssl
import urllib.error
import urllib.request
from html import escape

import certifi

_SSL_CTX = ssl.create_default_context(cafile=certifi.where())

log = logging.getLogger(__name__)

_MAILERSEND_API_URL = "https://api.mailersend.com/v1/email"


def _mask_email(email):
    """Mask an email address for logs."""
    if not email or "@" not in email:
        return "?"
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        local_mask = "*" * len(local)
    else:
        local_mask = local[:1] + "*" * (len(local) - 2) + local[-1:]
    return f"{local_mask}@{domain}"


def _mailersend_config():
    token = (os.environ.get("MAILERSEND_API_TOKEN") or "").strip()
    from_email = (os.environ.get("MAIL_FROM_EMAIL") or "").strip()
    from_name = (os.environ.get("MAIL_FROM_NAME") or "Villages Golf").strip()
    enabled = bool(token and from_email)
    return {
        "enabled": enabled,
        "token": token,
        "from_email": from_email,
        "from_name": from_name,
    }


def send_email(recipient_email, subject, text_body, html_body=None):
    """Send one transactional email through MailerSend."""
    cfg = _mailersend_config()
    if not recipient_email or not subject or not text_body:
        log.warning("email.skip missing recipient, subject, or text body")
        return False
    if not cfg["enabled"]:
        log.warning("email.skip mailersend not configured recipient=%s", _mask_email(recipient_email))
        return False

    payload = {
        "from": {
            "email": cfg["from_email"],
            "name": cfg["from_name"],
        },
        "to": [
            {
                "email": recipient_email,
            }
        ],
        "subject": subject,
        "text": text_body,
        "html": html_body or f"<pre>{escape(text_body)}</pre>",
    }

    req = urllib.request.Request(
        _MAILERSEND_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {cfg['token']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "VillagesGolfApp/1.0",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15, context=_SSL_CTX) as resp:
            message_id = resp.headers.get("x-message-id", "")
            log.info(
                "email.sent recipient=%s status=%s message_id=%s",
                _mask_email(recipient_email),
                getattr(resp, "status", "?"),
                message_id,
            )
            return True
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = "<unreadable>"
        # 401/403 mean the API token is missing, revoked, or the sender domain is
        # not verified: a permanent misconfiguration that silently drops every
        # email, not a transient blip. Log it at ERROR so a dead token is caught
        # instead of hiding at WARNING and looking like a one-off network error.
        if exc.code in (401, 403):
            log.error(
                "email.auth_fail recipient=%s status=%s body=%s "
                "(check MAILERSEND_API_TOKEN is valid and MAIL_FROM_EMAIL is a "
                "verified MailerSend sender)",
                _mask_email(recipient_email),
                exc.code,
                body,
            )
        else:
            log.warning(
                "email.fail recipient=%s status=%s body=%s",
                _mask_email(recipient_email),
                exc.code,
                body,
            )
        return False
    except Exception as exc:
        log.warning("email.error recipient=%s error=%s", _mask_email(recipient_email), exc)
        return False


def send_request_result(recipient_email, result, play_date_label,
                        courses=None, reservation=None, requested_by=None):
    """Notify a golfer of their tee-time request outcome after the nightly
    assignment. `result` is 'assigned', 'not_assigned', or 'unknown'.
    `reservation` (when assigned) is a dict with reservation_no/course/
    display_time. `requested_by` is set when the recipient is another golfer on
    the request, and names the golfer who submitted it."""
    date = play_date_label or "your requested date"
    course_list = ", ".join(courses) if courses else ""

    if result in ("assigned", "matched") and reservation:
        res_no = reservation.get("reservation_no", "")
        course = reservation.get("course", "") or course_list
        tee = reservation.get("display_time") or reservation.get("time") or ""
        subject = f"Matching Tee Time Found: {date}"
        found = ("We found a reservation matching your request details." if not requested_by else
                 f"We found a reservation matching the request {requested_by} submitted for your group.")
        text = (
            f"{found}\n"
            "This confirms a reservation is listed, not how it was assigned.\n\n"
            f"Date: {date}\n"
            f"Time: {tee}\n"
            f"Course: {course}\n"
            f"Reservation #{res_no}\n\n"
            "See 'My Tee Times' in the app for details."
        )
        html = (
            f"<p><strong>{escape(found)}</strong></p>"
            "<p>This confirms a reservation is listed, not how it was assigned.</p>"
            f"<p>Date: {escape(str(date))}<br>Time: {escape(str(tee))}<br>Course: {escape(str(course))}<br>"
            f"Reservation #{escape(str(res_no))}</p>"
            "<p>See “My Tee Times” in the app for details.</p>"
        )
    elif result == "not_assigned":
        subject = f"Tee Time Request Not Assigned: {date}"
        text = (
            f"Your tee-time request for {date} was not assigned this time.\n\n"
            + (f"Courses requested: {course_list}\n\n" if course_list else "")
            + "You can still reserve an open tee time 1 to 3 days before play, "
            "either in the app (Book Tee Time) or by calling the golf shop."
        )
        html = (
            f"<p>Your tee-time request for <strong>{escape(str(date))}</strong> was not "
            "assigned this time.</p>"
            + (f"<p>Courses requested: {escape(course_list)}</p>" if course_list else "")
            + "<p>You can still reserve an open tee time 1 to 3 days before play, "
            "either in the app (Book Tee Time) or by calling the golf shop.</p>"
        )
    else:  # unknown / error
        subject = f"Could Not Check Your Tee Time Request: {date}"
        text = (
            f"We were unable to check whether your request for {date} was "
            "assigned. Please check 'My Tee Times' in the app or call the golf "
            "shop to confirm."
        )
        html = (
            f"<p>We were unable to check whether your request for "
            f"<strong>{escape(str(date))}</strong> was assigned. Please check "
            "“My Tee Times” in the app or call the golf shop to confirm.</p>"
        )
    return send_email(recipient_email, subject, text, html)


def send_booking_confirmation(recipient_email, reservation_no, course, display_time,
                              date_label, golfer_names, guest_count=0):
    """Send a booking confirmation email. Queued rows from before guests were
    supported carry no guest_count, so it defaults to 0."""
    guests = (guest_count if isinstance(guest_count, int) and not isinstance(guest_count, bool)
              and 1 <= guest_count <= 3 else 0)
    guest_str = "" if not guests else ("1 guest" if guests == 1 else f"{guests} guests")
    if golfer_names:
        golfers_str = ", ".join(golfer_names)
        if guest_str:
            golfers_str += f" + {guest_str}"
    else:
        golfers_str = guest_str or "N/A"
    subject = f"Tee Time Confirmed: {course} at {display_time}"
    text = (
        f"Tee Time Confirmed!\n\n"
        f"Reservation #{reservation_no}\n"
        f"Date: {date_label}\n"
        f"Time: {display_time}\n"
        f"Course: {course}\n"
        f"Golfers: {golfers_str}\n"
    )
    html = (
        "<p><strong>Tee Time Confirmed!</strong></p>"
        f"<p>Reservation #{escape(str(reservation_no))}<br>"
        f"Date: {escape(str(date_label))}<br>"
        f"Time: {escape(str(display_time))}<br>"
        f"Course: {escape(str(course))}<br>"
        f"Golfers: {escape(golfers_str)}</p>"
    )
    return send_email(recipient_email, subject, text, html)
