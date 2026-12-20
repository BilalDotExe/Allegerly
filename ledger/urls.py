from django.urls import path

from . import views

app_name = 'ledger'

urlpatterns = [
    path('', views.journal, name='journal'),
    path('entries/new/', views.entry_create, name='entry_create'),
    path('entries/<int:pk>/', views.entry_detail, name='entry_detail'),
    path('entries/<int:pk>/reverse/', views.entry_reverse, name='entry_reverse'),
    path('accounts/', views.account_list, name='accounts'),
    path('accounts/new/', views.account_create, name='account_create'),
    path('accounts/<int:pk>/', views.account_ledger, name='account_ledger'),
    path('accounts/<int:pk>/edit/', views.account_edit, name='account_edit'),
    path('statements/', views.profit_loss, name='profit_loss'),
    path('statements/balance-sheet/', views.balance_sheet, name='balance_sheet'),
    path('statements/trial-balance/', views.trial_balance, name='trial_balance'),
    path('statements/cash/', views.cash_summary, name='cash_summary'),
]
