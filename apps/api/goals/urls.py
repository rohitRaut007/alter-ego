from django.urls import path

from . import views

urlpatterns = [
    path("onboarding/seed", views.SeedView.as_view(), name="onboarding-seed"),
    path("goals/current", views.GoalCurrentView.as_view(), name="goal-current"),
    path("goals/current/plan", views.PlanView.as_view(), name="goal-plan"),
    path("goals/current/presence", views.PresenceOptInView.as_view(), name="goal-presence"),
    path("goals/current/cards/<str:key>", views.CardView.as_view(), name="goal-card"),
    path("goals/current/cards/<str:key>/answer", views.CardAnswerView.as_view(),
         name="goal-card-answer"),
    path("goals/current/cards/<str:key>/retry", views.CardRetryView.as_view(),
         name="goal-card-retry"),
]
