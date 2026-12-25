from django.contrib import admin
from django.utils.html import format_html
from .models import Bank, UserBank, BankSettings


@admin.register(BankSettings)
class BankSettingsAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'max_banks_per_user',
        'max_banks_idr_per_user',
        'max_banks_foreign_per_user',
        'created_at',
        'updated_at',
    )
    readonly_fields = ('created_at', 'updated_at')
    
    def has_add_permission(self, request):
        # Hanya boleh ada satu settings record
        return not BankSettings.objects.exists()
    
    def has_delete_permission(self, request, obj=None):
        # Tidak boleh delete settings
        return False


@admin.register(Bank)
class BankAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'code', 'name', 'logo_preview', 'currency_code', 'category', 'is_active', 'min_withdrawal', 'max_withdrawal',
        'withdrawal_fee', 'withdrawal_fee_fixed', 'processing_time', 'created_at'
    )
    search_fields = ('code', 'name')
    list_filter = ('category', 'currency_code', 'is_active',)
    list_editable = ('category',)
    fields = (
        ('code', 'name'),
        ('currency_code', 'category'),
        ('logo', 'logo_preview'),
        'is_active',
        ('min_withdrawal', 'max_withdrawal'),
        ('withdrawal_fee', 'withdrawal_fee_fixed'),
        'processing_time',
        ('created_at', 'updated_at'),
    )
    readonly_fields = ('logo_preview', 'created_at', 'updated_at')

    def logo_preview(self, obj):
        if obj.logo:
            return format_html('<img src="{}" style="height:32px;width:auto;max-width:120px;object-fit:contain;" />', obj.logo.url)
        return '-'
    logo_preview.short_description = 'Logo'


@admin.register(UserBank)
class UserBankAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'bank', 'account_name', 'account_number', 'phone', 'is_default', 'created_at')
    search_fields = ('user__phone', 'bank__name', 'account_number', 'phone')
    list_filter = ('bank', 'is_default')
    readonly_fields = ('created_at', 'updated_at')
    autocomplete_fields = ('user', 'bank')
