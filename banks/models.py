from django.conf import settings
from django.db import models
from django.utils import timezone


class BankSettings(models.Model):
    """Settings untuk konfigurasi bank system"""
    max_banks_per_user = models.PositiveSmallIntegerField(
        default=1,
        help_text="Maksimal jumlah bank yang bisa dimiliki user"
    )
    max_banks_idr_per_user = models.PositiveSmallIntegerField(
        default=0,
        help_text="Maksimal jumlah bank IDR yang bisa dimiliki user (0 = ikut Max Banks Per User)",
    )
    max_banks_foreign_per_user = models.PositiveSmallIntegerField(
        default=0,
        help_text="Maksimal jumlah bank non-IDR yang bisa dimiliki user (0 = ikut Max Banks Per User)",
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'bank_settings'
        verbose_name = 'Bank Settings'
        verbose_name_plural = 'Bank Settings'

    def __str__(self):
        return f"Max Banks Per User: {self.max_banks_per_user}"

    @classmethod
    def get_max_banks_per_user(cls):
        """Get current max banks per user setting"""
        settings_obj = cls.objects.first()
        return settings_obj.max_banks_per_user if settings_obj else 1

    @classmethod
    def get_max_banks_per_user_by_currency(cls, currency_code: str):
        settings_obj = cls.objects.first()
        base = settings_obj.max_banks_per_user if settings_obj else 1
        code = (currency_code or "").strip().upper()
        if not settings_obj:
            return base
        if code == "IDR":
            return settings_obj.max_banks_idr_per_user or base
        return settings_obj.max_banks_foreign_per_user or base


class Bank(models.Model):
    CURRENCY_CHOICES = [
        ("IDR", "IDR (Rupiah)"),
        ("USD", "USD (US Dollar)"),
        ("EUR", "EUR (Euro)"),
        ("SGD", "SGD (Singapore Dollar)"),
        ("MYR", "MYR (Ringgit)"),
        ("PHP", "PHP (Philippine Peso)"),
    ]

    CATEGORY_CHOICES = [
        ("BANK", "Bank"),
        ("EWALLET", "E-Wallet"),
    ]

    code = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=100)
    currency_code = models.CharField(
        max_length=10,
        choices=CURRENCY_CHOICES,
        default="IDR",
        help_text="Kategori currency untuk bank ini (mis. bank IDR vs bank USD).",
    )
    category = models.CharField(
        max_length=10,
        choices=CATEGORY_CHOICES,
        default="BANK",
        help_text="Kategori untuk memisahkan rekening bank dan e-wallet.",
    )
    is_active = models.BooleanField(default=True)
    logo = models.ImageField(
        upload_to='banks/logos/',
        blank=True,
        null=True,
        help_text="Upload gambar logo bank untuk ditampilkan di aplikasi (PNG/JPG).",
    )
    min_withdrawal = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    max_withdrawal = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    withdrawal_fee = models.DecimalField(max_digits=7, decimal_places=2, default=0)  # percentage or flat
    withdrawal_fee_fixed = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    processing_time = models.PositiveSmallIntegerField(default=1)  # in days

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'banks'
        ordering = ['name']

    def __str__(self):
        return f"{self.name} ({self.code})"


class UserBank(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='user_banks')
    bank = models.ForeignKey(Bank, on_delete=models.PROTECT, related_name='user_banks')
    account_name = models.CharField(max_length=100)
    account_number = models.CharField(max_length=50)
    phone = models.CharField(max_length=30, blank=True, default="")
    is_default = models.BooleanField(default=False)

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'user_banks'
        constraints = [
            models.UniqueConstraint(fields=['user', 'bank'], name='unique_user_bank_combination'),
            models.UniqueConstraint(fields=['user'], condition=models.Q(is_default=True), name='unique_default_bank_per_user'),
        ]

    def __str__(self):
        return f"{self.user.phone} - {self.bank.name} {self.account_number}"

    def save(self, *args, **kwargs):
        from accounts.models import sanitize_user_text

        # Sanitasi XSS untuk field teks yang diisi user
        self.account_name = sanitize_user_text(self.account_name or "")
        self.account_number = sanitize_user_text(self.account_number or "")
        self.phone = sanitize_user_text(self.phone or "")

        # Jika ini adalah bank pertama user, set sebagai default
        if not UserBank.objects.filter(user=self.user).exists():
            self.is_default = True
        
        # Jika set sebagai default, unset default lainnya
        if self.is_default:
            UserBank.objects.filter(user=self.user, is_default=True).update(is_default=False)
        
        super().save(*args, **kwargs)
