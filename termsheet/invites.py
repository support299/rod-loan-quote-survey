"""
Invite and password-reset emails for term sheet users, sent by GHL.

Same approach as the CEO dashboard (dashboard/invites.py), with its own fields, tags and links:
  1. make a one-time "set your password" link to termsheet.flipfunding.com,
  2. find or create the person as a GHL contact (tagged "termsheet user"),
  3. write the link into a contact field ("Termsheet Invite Link" / "Termsheet Password Reset Link"),
  4. remove and re-add a trigger tag ("termsheet-invite" / "termsheet-password-reset"),
and a GHL workflow listening for that tag sends the email with the link.

Links are signed with Django's password-reset tokens (with a term sheet salt, so a dashboard link
never works here), stop working once the password is set or the user signs in, and expire:
invites after 7 days, resets after 1 day.
"""
import logging
from dataclasses import dataclass

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils.encoding import force_bytes, force_str
from django.utils.http import base36_to_int, urlsafe_base64_decode, urlsafe_base64_encode

from dashboard.invites import _tags, user_email
from documents.ghl_service import (
    GHL_CONTACTS_BASE,
    _auth_headers,
    _split_full_name,
    list_location_custom_fields,
    lookup_duplicate_contact,
    update_contact_custom_fields,
)

from .permissions import profile_of

logger = logging.getLogger(__name__)

KIND_INVITE = "invite"
KIND_RESET = "reset"

TERMSHEET_USER_TAG = "termsheet user"


@dataclass(frozen=True)
class LinkKind:
    field_name: str  # GHL contact custom field that holds the link
    trigger_tag: str  # adding this tag starts the GHL workflow that sends the email
    max_age: int  # seconds the link stays valid


KINDS = {
    KIND_INVITE: LinkKind("Termsheet Invite Link", "termsheet-invite", 7 * 24 * 3600),
    KIND_RESET: LinkKind("Termsheet Password Reset Link", "termsheet-password-reset", 24 * 3600),
}

# Contact fields `termsheet_invite_fields --apply` creates in GHL.
GHL_CONTACT_FIELDS = [{"name": k.field_name, "data_type": "TEXT"} for k in KINDS.values()]


class InviteError(Exception):
    """Something the admin should see (e.g. the GHL field is missing)."""


class _KindTokenGenerator(PasswordResetTokenGenerator):
    """Django's reset token, with a term sheet salt per kind and its own expiry."""

    def __init__(self, kind):
        super().__init__()
        self.key_salt = f"termsheet.invites.{kind}"
        self.max_age = KINDS[kind].max_age

    def check_token(self, user, token):
        if not super().check_token(user, token):  # signature, used/changed, PASSWORD_RESET_TIMEOUT
            return False
        try:
            issued = base36_to_int(token.split("-")[0])
        except ValueError:
            return False
        return self._num_seconds(self._now()) - issued <= self.max_age


TOKENS = {kind: _KindTokenGenerator(kind) for kind in KINDS}


def frontend_url():
    return getattr(settings, "TERMSHEET_FRONTEND_URL", "").rstrip("/")


def make_link(user, kind):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = TOKENS[kind].make_token(user)
    return f"{frontend_url()}/set-password?kind={kind}&uid={uid}&token={token}"


def user_from_link(kind, uid, token):
    """The term sheet user the link belongs to, or None if the link is invalid, used, expired or the login is off."""
    if kind not in KINDS or not uid or not token:
        return None
    try:
        pk = force_str(urlsafe_base64_decode(uid))
        user = get_user_model().objects.get(pk=pk)
    except (ValueError, TypeError, OverflowError, get_user_model().DoesNotExist):
        return None
    if not user.is_active or profile_of(user) is None or not TOKENS[kind].check_token(user, token):
        return None
    return user


# ---------------------------------------------------------------- GHL

def _account():
    from documents.survey_opportunity import get_default_ghl_account

    account = get_default_ghl_account()
    if not account:
        raise InviteError("GHL is not connected.")
    return account


def _contact_field_id(account, field_name):
    fields = list_location_custom_fields(account.location_id, model="contact", access_token=account.access_token)
    for f in fields:
        if (f.get("name") or "").strip().lower() == field_name.lower():
            return f.get("id")
    raise InviteError(f'The GHL contact field "{field_name}" is missing. Run termsheet_invite_fields --apply.')


def _contact_for(account, user, email):
    contact = lookup_duplicate_contact(account.location_id, email=email, access_token=account.access_token)
    if contact and contact.get("id"):
        return contact["id"]
    return _create_contact(account, user, email)


def _create_contact(account, user, email):
    """
    New GHL contact for a team member, tagged "termsheet user" from the start so GHL
    workflows that fire on new contacts (lead follow-ups etc.) can skip staff.
    """
    profile = getattr(user, "termsheet_profile", None)
    first, last = _split_full_name((profile.display_name if profile else "") or user.get_full_name())
    payload = {"locationId": account.location_id, "email": email, "tags": [TERMSHEET_USER_TAG],
               "source": "Term Sheet App"}
    if first:
        payload["firstName"] = first
    if last:
        payload["lastName"] = last
    headers = _auth_headers(account.access_token)
    headers["Content-Type"] = "application/json"
    resp = requests.post(GHL_CONTACTS_BASE + "/", headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    data = resp.json() if resp.content else {}
    contact_id = (data.get("contact") or data).get("id")
    if not contact_id:
        raise InviteError("GHL did not return a contact id.")
    return contact_id


def send_link(user, kind):
    """
    Put a fresh link on the user's GHL contact and fire the workflow tag.
    Returns the GHL contact id. Raises InviteError with a message for the admin.
    """
    email = user_email(user)
    if not email:
        raise InviteError("This user has no email address. Add one first.")
    spec = KINDS[kind]
    account = _account()
    try:
        field_id = _contact_field_id(account, spec.field_name)
        contact_id = _contact_for(account, user, email)
        # Link first, then the tag, so the workflow reads the new link.
        update_contact_custom_fields(
            contact_id, [{"id": field_id, "field_value": make_link(user, kind)}], access_token=account.access_token
        )
        # GHL only triggers on a tag being added, so drop it first in case it is still there.
        _tags("DELETE", contact_id, [spec.trigger_tag], account.access_token)
        _tags("POST", contact_id, [TERMSHEET_USER_TAG, spec.trigger_tag], account.access_token)
    except requests.RequestException as exc:
        logger.exception("Term sheet %s email for user %s failed in GHL", kind, user.pk)
        raise InviteError("Could not reach GHL to send the email. Please try again.") from exc
    logger.info("Term sheet %s email queued in GHL for user %s (contact %s)", kind, user.pk, contact_id)
    return contact_id
