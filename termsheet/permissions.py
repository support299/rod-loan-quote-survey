from rest_framework.permissions import BasePermission

TOKEN_CLAIM = "termsheet"


def profile_of(user):
    if not user or not user.is_authenticated:
        return None
    profile = getattr(user, "termsheet_profile", None)
    return profile if profile and profile.is_active else None


class IsTermsheetUser(BasePermission):
    """Signed in through the term sheet login (not a CEO dashboard token) with an active profile."""

    message = "Please sign in to the term sheet app."

    def has_permission(self, request, view):
        token = request.auth
        if token is None or not token.get(TOKEN_CLAIM):
            return False
        return profile_of(request.user) is not None


class IsFormulaEditor(IsTermsheetUser):
    message = "Only an admin or a formula editor can change formulas."

    def has_permission(self, request, view):
        return super().has_permission(request, view) and profile_of(request.user).can_edit_formulas


class IsTermsheetAdmin(IsTermsheetUser):
    message = "Only an admin can manage users and see the activity log."

    def has_permission(self, request, view):
        return super().has_permission(request, view) and profile_of(request.user).is_admin
