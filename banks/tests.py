import base64
import json
import os
import shutil
import tempfile
from io import BytesIO

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image
from rest_framework.test import APIClient

from .models import Bank, UserBank


def make_png(name='bca.png'):
    buf = BytesIO()
    Image.new('RGBA', (8, 8), (0, 0, 0, 0)).save(buf, 'PNG')
    return SimpleUploadedFile(name, buf.getvalue(), content_type='image/png')


def unwrap_json(resp):
    """Buka payload terenkripsi SaltedBase64ReverseJSONRenderer."""
    body = resp.json()
    if isinstance(body, dict) and isinstance(body.get('data'), str):
        raw = body['data'][::-1]
        salt = getattr(settings, 'RESPONSE_ENCODE_SALT', '')
        if salt and raw.endswith(salt):
            raw = raw[:-len(salt)]
        return json.loads(base64.b64decode(raw))
    return body


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class BankLogoAdminTest(TestCase):
    """Logo bank bisa di-upload dan di-preview dari menu admin Django."""

    def setUp(self):
        self.media = tempfile.mkdtemp(prefix='banks-test-media-')
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        self.override = override_settings(MEDIA_ROOT=self.media)
        self.override.enable()
        self.addCleanup(self.override.disable)

        User = get_user_model()
        self.admin = User.objects.create(
            username='banklogo-admin',
            phone='08123450201',
            email='banklogo-admin@example.com',
            is_staff=True,
            is_superuser=True,
        )
        self.client = Client()
        self.client.force_login(self.admin)
        self.bank = Bank.objects.create(code='BCA', name='BCA')

    def _change_url(self):
        return reverse('admin:banks_bank_change', args=[self.bank.pk])

    def test_logo_upload_and_preview_in_admin(self):
        resp = self.client.get(self._change_url())
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'enctype="multipart/form-data"')
        self.assertContains(resp, 'type="file" name="logo"')

        resp = self.client.post(self._change_url(), {
            'code': 'BCA',
            'name': 'BCA',
            'currency_code': 'IDR',
            'category': 'BANK',
            'is_active': 'on',
            'logo': make_png(),
            'min_withdrawal': '0',
            'max_withdrawal': '0',
            'withdrawal_fee': '0',
            'withdrawal_fee_fixed': '0',
            'processing_time': '1',
        })
        self.assertEqual(resp.status_code, 302)
        self.bank.refresh_from_db()
        self.assertTrue(self.bank.logo.name.startswith('banks/logos/'))
        self.assertTrue(os.path.isfile(self.bank.logo.path))

        resp = self.client.get(self._change_url())
        self.assertContains(resp, self.bank.logo.url)
        resp = self.client.get(reverse('admin:banks_bank_changelist'))
        self.assertContains(resp, self.bank.logo.url)


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class BankLogoApiTest(TestCase):
    """Logo bank ikut keluar di API bank master dan bank milik user."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create(
            username='banklogo-user',
            phone='08123450202',
            email='banklogo-user@example.com',
        )
        self.bank = Bank.objects.create(code='BCA', name='BCA', logo='banks/logos/bca.png')
        UserBank.objects.create(
            user=self.user, bank=self.bank, account_name='Budi Santoso', account_number='1234567890'
        )

    def test_banks_list_exposes_logo(self):
        resp = self.client.get('/api/banks/')
        self.assertEqual(resp.status_code, 200)
        row = next(b for b in unwrap_json(resp) if b['code'] == 'BCA')
        self.assertEqual(row['logo'], '/media/banks/logos/bca.png')

    def test_user_bank_list_exposes_bank_logo(self):
        api = APIClient()
        api.force_authenticate(user=self.user)
        resp = api.get('/api/banks/user/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(unwrap_json(resp)[0]['bank_logo'], '/media/banks/logos/bca.png')

    def test_user_bank_without_logo_returns_null(self):
        Bank.objects.create(code='BRI', name='BRI')
        self.bank.logo = None
        self.bank.save(update_fields=['logo'])
        api = APIClient()
        api.force_authenticate(user=self.user)
        resp = api.get('/api/banks/user/')
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(unwrap_json(resp)[0]['bank_logo'])
