from django.conf import settings
from django.db import models

ROLE_ADMIN = "admin"
ROLE_EDITOR = "editor"
ROLE_ANALYST = "analyst"
ROLE_CHOICES = [
    (ROLE_ADMIN, "Admin / CEO"),
    (ROLE_EDITOR, "Formula Editor"),
    (ROLE_ANALYST, "Loan Analyst"),
]


class TermsheetProfile(models.Model):
    """
    A login for the term sheet app. Separate from the CEO dashboard: only users with
    this profile can sign in at termsheet.flipfunding.com.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="termsheet_profile")
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=ROLE_ANALYST)
    display_name = models.CharField(max_length=120, blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.display_name or self.user.get_username()} ({self.role})"

    @property
    def is_admin(self):
        return self.role == ROLE_ADMIN

    @property
    def can_edit_formulas(self):
        """Admins and formula editors. Editors cannot manage users or see the activity log."""
        return self.role in (ROLE_ADMIN, ROLE_EDITOR)


class Product(models.Model):
    """One loan calculator (one Excel file). config holds steps, formulas, tables and lists."""

    key = models.SlugField(max_length=60, unique=True)
    name = models.CharField(max_length=160)
    family = models.CharField(max_length=40, blank=True, default="")
    description = models.CharField(max_length=255, blank=True, default="")
    source_file = models.CharField(max_length=255, blank=True, default="")
    sort = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    config = models.JSONField(default=dict)
    version = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")

    class Meta:
        ordering = ["sort", "name"]

    def __str__(self):
        return self.name


class ProductVersion(models.Model):
    """Every published config, so a saved term sheet can always be shown with the formulas it used."""

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="versions")
    version = models.PositiveIntegerField()
    config = models.JSONField()
    note = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")

    class Meta:
        ordering = ["-version"]
        unique_together = [("product", "version")]

    def __str__(self):
        return f"{self.product.key} v{self.version}"


class Quote(models.Model):
    """A saved term sheet: the inputs plus the product version they were priced with."""

    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="quotes")
    version = models.ForeignKey(ProductVersion, on_delete=models.PROTECT, related_name="quotes")
    title = models.CharField(max_length=255, blank=True, default="")
    inputs = models.JSONField(default=dict)
    summary = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="termsheet_quotes")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # The GHL opportunity this term sheet belongs to, and when it was last sent to its Termsheet folder.
    ghl_opportunity_id = models.CharField(max_length=64, blank=True, default="")
    ghl_opportunity_name = models.CharField(max_length=512, blank=True, default="")
    ghl_sent_at = models.DateTimeField(null=True, blank=True)
    ghl_sent_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return self.title or f"Quote {self.pk}"


class ActivityLog(models.Model):
    """Who did what, for admins: user changes, deleted term sheets, formula publishes."""

    USER_CREATED = "user_created"
    USER_UPDATED = "user_updated"
    QUOTE_DELETED = "quote_deleted"
    FORMULAS_PUBLISHED = "formulas_published"
    SENT_TO_GHL = "sent_to_ghl"
    INVITE_SENT = "invite_sent"
    PASSWORD_RESET_REQUESTED = "password_reset_requested"
    PASSWORD_SET = "password_set"
    ACTIONS = [
        (USER_CREATED, "User created"),
        (USER_UPDATED, "User changed"),
        (QUOTE_DELETED, "Term sheet deleted"),
        (FORMULAS_PUBLISHED, "Formulas published"),
        (SENT_TO_GHL, "Term sheet sent to GHL"),
        (INVITE_SENT, "Invite or reset email sent"),
        (PASSWORD_RESET_REQUESTED, "Forgot password"),
        (PASSWORD_SET, "Password set from email link"),
    ]

    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="+")
    actor_name = models.CharField(max_length=150, blank=True, default="")  # kept if the user is deleted
    action = models.CharField(max_length=40, choices=ACTIONS)
    summary = models.CharField(max_length=500)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.actor_name}: {self.summary}"
