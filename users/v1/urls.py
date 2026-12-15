from django.urls import path

from users.v1 import mobile
from users.v1.views import CurrentUserView, LoginUserView, LoginWithEmailView, UserSearchView

urlpatterns = [
    path('login/google-id-token/', mobile.GoogleLogin.as_view(), name='google-id-token'),
    path('login/email/mobile/', mobile.ReviewerLogin.as_view(), name='review-login'),
    path('token/refresh/', mobile.Refresh.as_view(), name='mobile-refresh'),
    path('reattest/', mobile.Reattest.as_view(), name='reattest'),
    path('logout/', mobile.Logout.as_view(), name='mobile-logout'),
    path('logout/revoke/', mobile.OfflineLogout.as_view(), name='offline-logout'),
    path('login', LoginUserView.as_view(), name='login_user'),
    path('login/email', LoginWithEmailView.as_view(), name='login_with_email'),
    path('search/', UserSearchView.as_view(), name='user-search'),
    path('me/', CurrentUserView.as_view(), name='current_user'),
]
