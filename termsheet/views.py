from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.models import update_last_login
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from . import engine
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
            match = User.objects.filter(email__iexact=username).first()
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
    if with_result:
        data["inputs"] = q.inputs
        data["config"] = q.version.config
        data["result"] = run(q.version.config, q.inputs)
    return data


class QuoteListView(APIView):
    permission_classes = [IsTermsheetUser]

    def get(self, request):
        qs = Quote.objects.select_related("product", "version", "created_by__termsheet_profile",
                                          "updated_by__termsheet_profile")
        product = request.query_params.get("product")
        if product:
            qs = qs.filter(product__key=product)
        return Response([_quote_out(q) for q in qs[:500]])

    def post(self, request):
        p = get_object_or_404(Product, key=request.data.get("product"))
        version = p.versions.get(version=p.version)
        inputs = carry_inputs(version.config, request.data.get("inputs") or {})
        result = run(version.config, inputs)
        q = Quote.objects.create(product=p, version=version, inputs=inputs, summary=summary_from(result),
                                 title=str(request.data.get("title") or "")[:255], created_by=request.user,
                                 updated_by=request.user)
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


def _user_out(profile):
    u = profile.user
    return {"id": u.pk, "username": u.get_username(), "email": u.email, "display_name": profile.display_name,
            "role": profile.role, "is_active": profile.is_active, "last_login": u.last_login}


class UserListView(APIView):
    permission_classes = [IsTermsheetAdmin]

    def get(self, request):
        return Response([_user_out(p) for p in TermsheetProfile.objects.select_related("user").order_by("user__username")])

    def post(self, request):
        username = (request.data.get("username") or "").strip()
        password = request.data.get("password") or ""
        role = request.data.get("role") or "analyst"
        if not username or len(password) < 8 or role not in ROLES:
            return Response({"detail": "Username, a password of at least 8 characters and a valid role are required."},
                            status=status.HTTP_400_BAD_REQUEST)
        if User.objects.filter(username__iexact=username).exists():
            return Response({"detail": "That username is already taken."}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            user = User.objects.create_user(username=username, password=password,
                                            email=(request.data.get("email") or "").strip())
            profile = TermsheetProfile.objects.create(user=user, role=role,
                                                      display_name=(request.data.get("display_name") or "").strip())
        log(request, ActivityLog.USER_CREATED,
            f"Created user {profile.display_name or username} ({username}) as {ROLE_NAMES[role]}",
            user=username, role=role)
        return Response(_user_out(profile), status=status.HTTP_201_CREATED)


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
        if data.get("password") and len(data["password"]) < 8:
            return Response({"detail": "Password must be at least 8 characters."}, status=status.HTTP_400_BAD_REQUEST)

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
        if data.get("password"):
            profile.user.set_password(data["password"])
            profile.user.save(update_fields=["password"])
            changed.append("password reset")
        profile.save()
        if changed:
            who = profile.display_name or profile.user.get_username()
            log(request, ActivityLog.USER_UPDATED, f"Changed user {who}: {', '.join(changed)}",
                user=profile.user.get_username(), changes=changed)
        return Response(_user_out(profile))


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
