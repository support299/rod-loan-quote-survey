import re

import requests
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.models import update_last_login
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from dashboard.models import Deal
from documents.ghl_service import get_opportunity
from documents.survey_opportunity import get_default_ghl_account

from . import engine, ghl, invites
from .changes import diff_configs
from .models import ROLE_CHOICES, ActivityLog, Product, ProductVersion, Quote, TermsheetProfile
from .permissions import TOKEN_CLAIM, IsFormulaEditor, IsTermsheetAdmin, IsTermsheetUser, profile_of
from .services import carry_inputs, publish, run, summary_from

User = get_user_model()
ROLES = {r for r, _ in ROLE_CHOICES}
ROLE_NAMES = dict(ROLE_CHOICES)


def _who(user):
    """The name people know someone by: their display name, else their username."""
    if not user:
        return None
    profile = getattr(user, "termsheet_profile", None)
    return (profile.display_name if profile and profile.display_name else "") or user.get_username()


def log(request, action, summary, **details):
    ActivityLog.objects.create(actor=request.user, actor_name=_who(request.user) or "", action=action,
                               summary=summary[:500], details=details)


def _previous(version):
    return (ProductVersion.objects.filter(product_id=version.product_id, version__lt=version.version)
            .order_by("-version").first())


def _me(user):
    p = profile_of(user)
    return {
        "id": user.pk,
        "username": user.get_username(),
        "email": user.email,
        "display_name": (p.display_name if p else "") or user.get_full_name() or user.get_username(),
        "role": p.role if p else None,
        "is_admin": bool(p and p.is_admin),
        "can_edit_formulas": bool(p and p.can_edit_formulas),
    }


class LoginView(APIView):
    """Term sheet login. Only users with an active term sheet profile get a token."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        username = (request.data.get("username") or "").strip()
        password = request.data.get("password") or ""
        user = authenticate(request, username=username, password=password)
        if user is None and "@" in username:
            match = (User.objects.filter(email__iexact=username, termsheet_profile__isnull=False).first()
                     or User.objects.filter(email__iexact=username).first())
            if match:
                user = authenticate(request, username=match.get_username(), password=password)
        if user is None or profile_of(user) is None:
            return Response({"detail": "Wrong username or password."}, status=status.HTTP_401_UNAUTHORIZED)
        update_last_login(None, user)  # shown as "Last login" on the Users page
        refresh = RefreshToken.for_user(user)
        refresh[TOKEN_CLAIM] = True
        return Response({"access": str(refresh.access_token), "refresh": str(refresh), "user": _me(user)})


class MeView(APIView):
    permission_classes = [IsTermsheetUser]

    def get(self, request):
        return Response(_me(request.user))


def _product_brief(p):
    steps = (p.config or {}).get("steps", [])
    return {
        "key": p.key,
        "name": p.name,
        "family": p.family,
        "description": p.description,
        "source_file": p.source_file,
        "version": p.version,
        "updated_at": p.updated_at,
        "steps": [{"key": s.get("key"), "title": s.get("title"), "subtitle": s.get("subtitle", "")} for s in steps],
    }


class ProductListView(APIView):
    permission_classes = [IsTermsheetUser]

    def get(self, request):
        return Response([_product_brief(p) for p in Product.objects.filter(is_active=True)])


class ProductDetailView(APIView):
    """GET the current config. PUT (admin or formula editor) publishes an edited config as a new version."""

    def get_permissions(self):
        return [IsFormulaEditor()] if self.request.method == "PUT" else [IsTermsheetUser()]

    def get(self, request, key):
        p = get_object_or_404(Product, key=key)
        return Response({**_product_brief(p), "config": p.config})

    def put(self, request, key):
        p = get_object_or_404(Product, key=key)
        config = request.data.get("config")
        if not isinstance(config, dict) or not isinstance(config.get("steps"), list):
            return Response({"detail": "config with steps is required."}, status=status.HTTP_400_BAD_REQUEST)
        problems = engine.validate_config(config)
        if problems:
            return Response({"detail": "Fix these before publishing.", "problems": problems},
                            status=status.HTTP_400_BAD_REQUEST)
        changed = [f for f in ("name", "description") if request.data.get(f)]
        for field in changed:
            setattr(p, field, str(request.data[field])[:255])
        if changed:
            p.save(update_fields=changed)  # publish() reloads the row, so save renames first
        before = p.config
        note = str(request.data.get("note") or "")
        p = publish(p, config, request.user, note=note)
        n = len(diff_configs(before, p.config))
        log(request, ActivityLog.FORMULAS_PUBLISHED, f"Published {p.name} v{p.version}" + (f": {note}" if note else ""),
            product=p.key, product_name=p.name, version=p.version, changes=n)
        return Response({**_product_brief(p), "config": p.config})


class ValidateView(APIView):
    permission_classes = [IsFormulaEditor]

    def post(self, request, key):
        get_object_or_404(Product, key=key)
        config = request.data.get("config") or {}
        return Response({"problems": engine.validate_config(config)})


class CalculateView(APIView):
    """
    Price a set of inputs. Admins and formula editors may send a draft config (from the formula editor) to test
    changes before publishing; everyone else always uses the published one.
    """

    permission_classes = [IsTermsheetUser]

    def post(self, request, key):
        p = get_object_or_404(Product, key=key)
        config = p.config
        draft = request.data.get("config")
        if draft is not None:
            if not profile_of(request.user).can_edit_formulas:
                return Response({"detail": "Only an admin or a formula editor can test a draft."}, status=status.HTTP_403_FORBIDDEN)
            config = draft
        version_id = request.data.get("version")
        if draft is None and version_id:
            config = get_object_or_404(ProductVersion, product=p, version=version_id).config
        try:
            result = run(config, request.data.get("inputs") or {})
        except Exception as e:  # noqa: BLE001 - a broken draft must not 500 the editor
            return Response({"detail": f"Could not calculate: {e}"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result)


class VersionListView(APIView):
    permission_classes = [IsTermsheetUser]

    def get(self, request, key):
        p = get_object_or_404(Product, key=key)
        versions = list(p.versions.select_related("created_by__termsheet_profile").order_by("version"))
        out = []
        for i, v in enumerate(versions):
            prev = versions[i - 1] if i else None
            out.append({"version": v.version, "note": v.note, "created_at": v.created_at,
                        "created_by": _who(v.created_by), "is_current": v.version == p.version,
                        "changes": len(diff_configs(prev.config, v.config)) if prev else None})
        return Response(out[::-1])


class VersionChangesView(APIView):
    """What changed in a version compared with the version before it."""

    permission_classes = [IsTermsheetUser]

    def get(self, request, key, version):
        p = get_object_or_404(Product, key=key)
        v = get_object_or_404(ProductVersion, product=p, version=version)
        prev = _previous(v)
        return Response({
            "version": v.version,
            "compared_with": prev.version if prev else None,
            "changes": diff_configs(prev.config, v.config) if prev else [],
        })


class VersionDetailView(APIView):
    permission_classes = [IsTermsheetUser]

    def get(self, request, key, version):
        p = get_object_or_404(Product, key=key)
        v = get_object_or_404(ProductVersion, product=p, version=version)
        return Response({"version": v.version, "note": v.note, "created_at": v.created_at, "config": v.config})


def _ghl_url(opportunity_id):
    account = get_default_ghl_account() if opportunity_id else None
    if not account:
        return ""
    return f"https://app.gohighlevel.com/v2/location/{account.location_id}/opportunities/{opportunity_id}"


def _deal_out(d):
    return {"id": d.ghl_id, "name": d.name, "contact": d.contact_name, "loan_id": d.loan_id,
            "property": d.property_address, "stage": d.stage_name, "status": d.status}


def _find_opportunity(opportunity_id):
    """{id, name, ...} from the dashboard's copy of GHL, else straight from GHL. None if it does not exist."""
    opportunity_id = (opportunity_id or "").strip()
    if not opportunity_id:
        return None
    deal = Deal.objects.filter(ghl_id=opportunity_id, deleted=False).first()
    if deal:
        return _deal_out(deal)
    account = get_default_ghl_account()
    if not account:
        return None
    try:
        opp = (get_opportunity(opportunity_id, access_token=account.access_token) or {}).get("opportunity") or {}
    except requests.RequestException:
        return None
    if not opp.get("id"):
        return None
    contact = opp.get("contact") or {}
    return {"id": opp["id"], "name": opp.get("name") or "", "contact": contact.get("name") or "", "loan_id": "",
            "property": "", "stage": "", "status": opp.get("status") or ""}


def _set_opportunity(q, opportunity_id):
    """Link (or with "" unlink) a GHL opportunity. Returns an error message or None."""
    opportunity_id = str(opportunity_id or "").strip()
    if opportunity_id == q.ghl_opportunity_id:
        return None
    if not opportunity_id:
        q.ghl_opportunity_id = q.ghl_opportunity_name = ""
        q.ghl_sent_at, q.ghl_sent_by = None, None
        return None
    opp = _find_opportunity(opportunity_id)
    if opp is None:
        return "That GHL opportunity was not found. Search for it again."
    q.ghl_opportunity_id, q.ghl_opportunity_name = opp["id"], opp["name"][:512]
    q.ghl_sent_at, q.ghl_sent_by = None, None  # not sent to this opportunity yet
    return None


def _quote_out(q, with_result=False):
    data = {
        "id": q.pk,
        "title": q.title,
        "product": q.product.key,
        "product_name": q.product.name,
        "version": q.version.version,
        "current_version": q.product.version,
        "summary": q.summary,
        "created_by": q.created_by.get_username() if q.created_by else None,  # login, used for delete rights
        "created_by_name": _who(q.created_by),
        "updated_by_name": _who(q.updated_by) or _who(q.created_by),
        "created_at": q.created_at,
        "updated_at": q.updated_at,
    }
    data["ghl"] = {
        "opportunity_id": q.ghl_opportunity_id,
        "opportunity_name": q.ghl_opportunity_name,
        "sent_at": q.ghl_sent_at,
        "sent_by": _who(q.ghl_sent_by),
    }
    if with_result:
        data["ghl"]["url"] = _ghl_url(q.ghl_opportunity_id)
        data["inputs"] = q.inputs
        data["config"] = q.version.config
        data["result"] = run(q.version.config, q.inputs)
    return data


class QuoteListView(APIView):
    permission_classes = [IsTermsheetUser]

    def get(self, request):
        qs = Quote.objects.select_related("product", "version", "created_by__termsheet_profile",
                                          "updated_by__termsheet_profile", "ghl_sent_by__termsheet_profile")
        product = request.query_params.get("product")
        if product:
            qs = qs.filter(product__key=product)
        return Response([_quote_out(q) for q in qs[:500]])

    def post(self, request):
        p = get_object_or_404(Product, key=request.data.get("product"))
        version = p.versions.get(version=p.version)
        inputs = carry_inputs(version.config, request.data.get("inputs") or {})
        result = run(version.config, inputs)
        q = Quote(product=p, version=version, inputs=inputs, summary=summary_from(result),
                  title=str(request.data.get("title") or "")[:255], created_by=request.user, updated_by=request.user)
        error = _set_opportunity(q, request.data.get("ghl_opportunity_id"))
        if error:
            return Response({"detail": error}, status=status.HTTP_400_BAD_REQUEST)
        q.save()
        return Response(_quote_out(q, with_result=True), status=status.HTTP_201_CREATED)


class QuoteDetailView(APIView):
    permission_classes = [IsTermsheetUser]

    def get(self, request, pk):
        return Response(_quote_out(get_object_or_404(Quote, pk=pk), with_result=True))

    def put(self, request, pk):
        """Save new inputs; the quote is re-priced with the product's current formulas."""
        q = get_object_or_404(Quote, pk=pk)
        q.version = q.product.versions.get(version=q.product.version)
        if "inputs" in request.data:
            q.inputs = request.data.get("inputs") or {}
        # Saved under older formulas: values of keys renamed since then move to the new keys.
        q.inputs = carry_inputs(q.version.config, q.inputs)
        if "title" in request.data:
            q.title = str(request.data.get("title") or "")[:255]
        if "ghl_opportunity_id" in request.data:
            error = _set_opportunity(q, request.data.get("ghl_opportunity_id"))
            if error:
                return Response({"detail": error}, status=status.HTTP_400_BAD_REQUEST)
        q.summary = summary_from(run(q.version.config, q.inputs))
        q.updated_by = request.user
        q.save()
        return Response(_quote_out(q, with_result=True))

    def delete(self, request, pk):
        q = get_object_or_404(Quote.objects.select_related("product", "created_by__termsheet_profile"), pk=pk)
        if q.created_by_id != request.user.pk and not profile_of(request.user).is_admin:
            return Response({"detail": "Only the person who saved it or an admin can delete it."},
                            status=status.HTTP_403_FORBIDDEN)
        name = q.title or (q.summary or {}).get("property") or f"Term sheet #{q.pk}"
        log(request, ActivityLog.QUOTE_DELETED, f"Deleted term sheet “{name}” ({q.product.name})",
            quote_id=q.pk, title=name, product=q.product.name, created_by=_who(q.created_by),
            created_at=q.created_at.isoformat(), loan_amount=(q.summary or {}).get("loan_amount"))
        q.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class OpportunitySearchView(APIView):
    """Find a GHL opportunity by name, borrower, Loan ID, property address, or its id / GHL link."""

    permission_classes = [IsTermsheetUser]

    def get(self, request):
        text = (request.query_params.get("q") or "").strip()
        out = []
        # A GHL link (…/opportunities/<id>?tab=… or …?opportunityId=<id>) or the bare id.
        match = (re.search(r"opportunit(?:ies/|yId=)([A-Za-z0-9]{15,40})(?![A-Za-z0-9])", text)
                 or re.fullmatch(r"(?=[A-Za-z]*[0-9])[A-Za-z0-9]{15,40}", text))
        if match:
            opp = _find_opportunity(match.group(1) if match.re.groups else match.group(0))
            if opp:
                out.append(opp)
        if len(text) >= 2 and not out:  # a found link/id is the answer; else search the words
            words = text.split()
            qs = Deal.objects.filter(deleted=False)
            for w in words:
                qs = qs.filter(Q(name__icontains=w) | Q(contact_name__icontains=w) | Q(loan_id__icontains=w)
                               | Q(property_address__icontains=w) | Q(entity_name__icontains=w))
            seen = {o["id"] for o in out}
            out += [_deal_out(d) for d in qs.order_by("-ghl_updated_at")[:15] if d.ghl_id not in seen]
        return Response(out)


class SendToGHLView(APIView):
    """Write the saved term sheet into the linked opportunity's Termsheet folder."""

    permission_classes = [IsTermsheetUser]

    def post(self, request, pk):
        q = get_object_or_404(Quote.objects.select_related("product", "version"), pk=pk)
        if not q.ghl_opportunity_id:
            return Response({"detail": "Pick the GHL opportunity first."}, status=status.HTTP_400_BAD_REQUEST)
        account = get_default_ghl_account()
        if not account:
            return Response({"detail": "GHL is not connected."}, status=status.HTTP_400_BAD_REQUEST)
        result = run(q.version.config, q.inputs)
        try:
            fields, _folder = ghl.load_fields(account)
            custom_fields, missing = ghl.build_custom_fields(q.product.name, q.version.config, result, fields)
            if missing:
                return Response({"detail": "These fields are missing in the GHL Termsheet folder: "
                                           + ", ".join(missing) + ". Ask an admin to create them."},
                                status=status.HTTP_400_BAD_REQUEST)
            ghl.send_to_opportunity(account, q.ghl_opportunity_id, custom_fields)
        except ghl.GHLSyncError as e:
            return Response({"detail": str(e)}, status=status.HTTP_502_BAD_GATEWAY)
        except requests.RequestException:
            return Response({"detail": "Could not reach GHL. Try again in a minute."}, status=status.HTTP_502_BAD_GATEWAY)
        Quote.objects.filter(pk=q.pk).update(ghl_sent_at=timezone.now(), ghl_sent_by=request.user)
        q.refresh_from_db()
        name = q.title or (q.summary or {}).get("property") or f"Term sheet #{q.pk}"
        log(request, ActivityLog.SENT_TO_GHL,
            f"Sent term sheet “{name}” ({q.product.name}) to GHL opportunity “{q.ghl_opportunity_name}”",
            quote_id=q.pk, opportunity_id=q.ghl_opportunity_id, fields=len(custom_fields))
        return Response(_quote_out(q)["ghl"] | {"url": _ghl_url(q.ghl_opportunity_id)})


def _user_out(profile, **extra):
    u = profile.user
    return {"id": u.pk, "username": u.get_username(), "email": u.email, "display_name": profile.display_name,
            "role": profile.role, "is_active": profile.is_active, "last_login": u.last_login,
            "has_password": u.has_usable_password(),  # False = invited, password not set yet
            **extra}


PASSWORD_BY_USER = "Admins don't set passwords. The user chooses their own from the invite or reset email."


def _clean_email(value):
    """Lower-cased email, '' when blank. Raises ValueError for a malformed address."""
    email = str(value or "").strip().lower()
    if email:
        try:
            validate_email(email)
        except ValidationError:
            raise ValueError("That email address doesn't look right.")
    return email


def _email_taken(email, exclude_pk=None):
    """Another term sheet login already uses this email (sign-in by email would be ambiguous)."""
    qs = User.objects.filter(email__iexact=email, termsheet_profile__isnull=False)
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return bool(email) and qs.exists()


def _send_link(request, profile):
    """
    Email an invite (no password yet) or a password reset (has one) through GHL, and log it.
    Returns {"sent": bool, "kind": ..., "error": ...}.
    """
    user = profile.user
    kind = invites.KIND_RESET if user.has_usable_password() else invites.KIND_INVITE
    who = profile.display_name or user.get_username()
    try:
        invites.send_link(user, kind)
    except invites.InviteError as exc:
        return {"sent": False, "kind": kind, "error": str(exc)}
    except Exception:  # never a 500 for the admin; the details are in the server log
        invites.logger.exception("Term sheet %s email for user %s failed", kind, user.pk)
        return {"sent": False, "kind": kind, "error": "Could not send the email. Please try again."}
    label = "invite" if kind == invites.KIND_INVITE else "password reset email"
    log(request, ActivityLog.INVITE_SENT, f"Sent {label} to {who} ({invites.user_email(user)})",
        user=user.get_username(), kind=kind)
    return {"sent": True, "kind": kind, "error": ""}


class UserListView(APIView):
    permission_classes = [IsTermsheetAdmin]

    def get(self, request):
        return Response([_user_out(p) for p in TermsheetProfile.objects.select_related("user").order_by("user__username")])

    def post(self, request):
        """
        Create a login and email an invite (through GHL). Admins never set passwords:
        the user chooses their own from the link in the invite.
        """
        if request.data.get("password"):
            return Response({"detail": PASSWORD_BY_USER}, status=status.HTTP_400_BAD_REQUEST)
        role = request.data.get("role") or "analyst"
        try:
            email = _clean_email(request.data.get("email"))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if not email or role not in ROLES:
            return Response({"detail": "An email and a valid role are required."}, status=status.HTTP_400_BAD_REQUEST)
        username = (request.data.get("username") or "").strip() or email
        if len(username) > 150:
            return Response({"detail": "Username is too long (150 characters at most). Enter a shorter username."},
                            status=status.HTTP_400_BAD_REQUEST)
        if User.objects.filter(username__iexact=username).exists():
            return Response({"detail": "That username is already taken."}, status=status.HTTP_400_BAD_REQUEST)
        if _email_taken(email):
            return Response({"detail": "Another term sheet login already uses that email."},
                            status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            # No password yet (unusable): they choose one from the invite.
            user = User.objects.create_user(username=username, password=None, email=email)
            profile = TermsheetProfile.objects.create(user=user, role=role,
                                                      display_name=(request.data.get("display_name") or "").strip()[:120])
        log(request, ActivityLog.USER_CREATED,
            f"Created user {profile.display_name or username} ({username}) as {ROLE_NAMES[role]}",
            user=username, role=role)
        return Response(_user_out(profile, invite=_send_link(request, profile)), status=status.HTTP_201_CREATED)


class UserDetailView(APIView):
    permission_classes = [IsTermsheetAdmin]

    def patch(self, request, pk):
        profile = get_object_or_404(TermsheetProfile.objects.select_related("user"), user_id=pk)
        data = request.data
        # Validate everything first, so a refused request changes nothing.
        if "role" in data:
            if data["role"] not in ROLES:
                return Response({"detail": "Unknown role."}, status=status.HTTP_400_BAD_REQUEST)
            if profile.user_id == request.user.pk and data["role"] != profile.role:
                return Response({"detail": "You cannot change your own role."}, status=status.HTTP_400_BAD_REQUEST)
        if "is_active" in data and profile.user_id == request.user.pk and not data["is_active"]:
            return Response({"detail": "You cannot deactivate yourself."}, status=status.HTTP_400_BAD_REQUEST)
        if data.get("password"):
            return Response({"detail": PASSWORD_BY_USER}, status=status.HTTP_400_BAD_REQUEST)
        email = None
        if "email" in data:
            try:
                email = _clean_email(data["email"])
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            if _email_taken(email, exclude_pk=profile.user_id):
                return Response({"detail": "Another term sheet login already uses that email."},
                                status=status.HTTP_400_BAD_REQUEST)

        changed = []  # plain-words list for the activity log (never the password itself)
        if "role" in data and data["role"] != profile.role:
            changed.append(f"role {ROLE_NAMES[profile.role]} → {ROLE_NAMES[data['role']]}")
            profile.role = data["role"]
        if "is_active" in data and bool(data["is_active"]) != profile.is_active:
            profile.is_active = bool(data["is_active"])
            changed.append("enabled" if profile.is_active else "disabled")
        if "display_name" in data:
            name = str(data["display_name"] or "").strip()[:120]
            if name != profile.display_name:
                changed.append(f"name “{profile.display_name}” → “{name}”")
                profile.display_name = name
        if email is not None and email != (profile.user.email or "").lower():
            changed.append(f"email “{profile.user.email}” → “{email}”")
            profile.user.email = email
            profile.user.save(update_fields=["email"])
        profile.save()
        if changed:
            who = profile.display_name or profile.user.get_username()
            log(request, ActivityLog.USER_UPDATED, f"Changed user {who}: {', '.join(changed)}",
                user=profile.user.get_username(), changes=changed)
        return Response(_user_out(profile))


class UserInviteView(APIView):
    """POST: (re)send the invite email, or a password-reset email if they already have a password."""

    permission_classes = [IsTermsheetAdmin]

    def post(self, request, pk):
        profile = get_object_or_404(TermsheetProfile.objects.select_related("user"), user_id=pk)
        if not profile.is_active or not profile.user.is_active:
            return Response({"detail": "This login is disabled. Enable it first."}, status=status.HTTP_400_BAD_REQUEST)
        result = _send_link(request, profile)
        if not result["sent"]:
            return Response({"detail": result["error"], **result}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(result)


MIN_PASSWORD = 8
FORGOT_PASSWORD_COOLDOWN = 120  # seconds between reset emails for the same user
LINK_INVALID = "This link has expired or has already been used. Ask for a new one."


class ForgotPasswordThrottle(AnonRateThrottle):
    scope = "termsheet_forgot_password"  # its own counter, not shared with the dashboard
    rate = "10/hour"


class ForgotPasswordView(APIView):
    """
    POST {email}: email a password-reset link (through GHL) if it belongs to an active term sheet
    user. Always answers the same way, so it can't be used to find out who has a login.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ForgotPasswordThrottle]

    def post(self, request):
        email = str(request.data.get("email") or "").strip().lower()
        if not email:
            return Response({"detail": "Enter your email address."}, status=status.HTTP_400_BAD_REQUEST)
        answer = Response({"detail": "If that email belongs to a term sheet login, a link is on its way."})
        user = (User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email), is_active=True,
                                    termsheet_profile__is_active=True).order_by("pk").first())
        if not user or not cache.add(f"termsheet:forgot:{user.pk}", 1, FORGOT_PASSWORD_COOLDOWN):
            return answer
        kind = invites.KIND_RESET if user.has_usable_password() else invites.KIND_INVITE
        try:
            invites.send_link(user, kind)
        except Exception:  # any failure must still give the same answer (no account probing, no 500)
            invites.logger.exception("Term sheet forgot-password email failed for user %s", user.pk)
            return answer
        ActivityLog.objects.create(actor=user, actor_name=_who(user) or "", action=ActivityLog.PASSWORD_RESET_REQUESTED,
                                   summary="Asked for a password reset email", details={"kind": kind})
        return answer


class SetPasswordView(APIView):
    """
    POST {kind, uid, token}: check an invite / reset link (returns who it is for).
    POST {kind, uid, token, password}: set the password; the link then stops working.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        kind = str(request.data.get("kind") or "")
        user = invites.user_from_link(kind, str(request.data.get("uid") or ""), str(request.data.get("token") or ""))
        if not user:
            return Response({"detail": LINK_INVALID}, status=status.HTTP_400_BAD_REQUEST)
        login = {"email": invites.user_email(user), "username": user.get_username()}
        if "password" not in request.data:
            return Response({"valid": True, "kind": kind, "name": _who(user), **login})
        password = str(request.data.get("password") or "")
        if len(password) < MIN_PASSWORD:
            return Response({"detail": f"Password must be at least {MIN_PASSWORD} characters."},
                            status=status.HTTP_400_BAD_REQUEST)
        user.set_password(password)
        user.save(update_fields=["password"])
        ActivityLog.objects.create(actor=user, actor_name=_who(user) or "", action=ActivityLog.PASSWORD_SET,
                                   summary=f"Set their password from the "
                                           f"{'invite' if kind == invites.KIND_INVITE else 'reset'} email",
                                   details={"kind": kind})
        return Response({"detail": "Password set. You can sign in now.", **login})


class ActivityView(APIView):
    """Admin activity log, newest first. ?action= filters by kind."""

    permission_classes = [IsTermsheetAdmin]

    def get(self, request):
        qs = ActivityLog.objects.all()
        action = request.query_params.get("action")
        if action:
            qs = qs.filter(action=action)
        return Response([
            {"id": a.id, "when": a.created_at, "who": a.actor_name or "system", "action": a.action,
             "action_label": a.get_action_display(), "summary": a.summary, "details": a.details}
            for a in qs[:500]
        ])
