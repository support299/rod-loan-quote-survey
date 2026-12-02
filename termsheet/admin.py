from django.contrib import admin

from .models import ActivityLog, Product, ProductVersion, Quote, TermsheetProfile


@admin.register(ActivityLog)
class ActivityLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor_name", "action", "summary")
    list_filter = ("action",)
    readonly_fields = ("actor", "actor_name", "action", "summary", "details", "created_at")


@admin.register(TermsheetProfile)
class TermsheetProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "display_name", "role", "is_active", "created_at")
    list_filter = ("role", "is_active")


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("name", "key", "family", "version", "is_active", "updated_at")


@admin.register(ProductVersion)
class ProductVersionAdmin(admin.ModelAdmin):
    list_display = ("product", "version", "note", "created_by", "created_at")
    list_filter = ("product",)


@admin.register(Quote)
class QuoteAdmin(admin.ModelAdmin):
    list_display = ("title", "product", "version", "created_by", "updated_at")
    list_filter = ("product",)
