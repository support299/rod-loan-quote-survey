from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView

from . import views

urlpatterns = [
    path("auth/login/", views.LoginView.as_view(), name="termsheet-login"),
    path("auth/forgot-password/", views.ForgotPasswordView.as_view(), name="termsheet-forgot-password"),
    path("auth/set-password/", views.SetPasswordView.as_view(), name="termsheet-set-password"),
    path("auth/refresh/", TokenRefreshView.as_view(), name="termsheet-token-refresh"),
    path("me/", views.MeView.as_view(), name="termsheet-me"),
    path("products/", views.ProductListView.as_view(), name="termsheet-products"),
    path("products/<slug:key>/", views.ProductDetailView.as_view(), name="termsheet-product"),
    path("products/<slug:key>/validate/", views.ValidateView.as_view(), name="termsheet-validate"),
    path("products/<slug:key>/calculate/", views.CalculateView.as_view(), name="termsheet-calculate"),
    path("products/<slug:key>/versions/", views.VersionListView.as_view(), name="termsheet-versions"),
    path("products/<slug:key>/versions/<int:version>/", views.VersionDetailView.as_view(), name="termsheet-version"),
    path("products/<slug:key>/versions/<int:version>/changes/", views.VersionChangesView.as_view(),
         name="termsheet-version-changes"),
    path("activity/", views.ActivityView.as_view(), name="termsheet-activity"),
    path("quotes/", views.QuoteListView.as_view(), name="termsheet-quotes"),
    path("quotes/<int:pk>/", views.QuoteDetailView.as_view(), name="termsheet-quote"),
    path("quotes/<int:pk>/send-to-ghl/", views.SendToGHLView.as_view(), name="termsheet-quote-send-ghl"),
    path("ghl/opportunities/", views.OpportunitySearchView.as_view(), name="termsheet-ghl-opportunities"),
    path("users/", views.UserListView.as_view(), name="termsheet-users"),
    path("users/<int:pk>/", views.UserDetailView.as_view(), name="termsheet-user"),
    path("users/<int:pk>/invite/", views.UserInviteView.as_view(), name="termsheet-user-invite"),
]
