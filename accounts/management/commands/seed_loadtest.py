from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand
from django.db import connection, transaction as db_transaction

from deposits.models import Deposit
from products.models import Transaction
from withdrawal.models import Withdrawal

User = get_user_model()

SEED_PASSWORD = "password123"
MAIN_USERNAME = "loadtest_main"
MAIN_PHONE = "081100000001"
MAIN_EMAIL = "loadtest.main@example.com"
MEMBER_PREFIX = "loadtest_member_"
TRX_MARKER = "LOADTEST-TRX-"
MBR_TRX_MARKER = "LOADTEST-MBR-"
DEP_MARKER = "LOADTEST-DEP-"

TRX_TYPES = [
    "DEPOSIT", "WITHDRAW", "INTEREST", "BONUS", "TRANSFER",
    "CASHBACK", "REDEEM", "MISSIONS", "VOUCHER", "ATTENDANCE",
]
TRX_STATUSES = ["COMPLETED", "COMPLETED", "COMPLETED", "PENDING", "PROCESSING"]
DEPOSIT_GATEWAYS = ["QRIS", "JAYAPAY", "BANKPAY", "ATPAY"]


class Command(BaseCommand):
    help = (
        "Seed 1 akun utama dengan banyak transaksi + ribuan anggota (downline "
        "bertingkat) untuk load test/perf. Password semua akun: password123"
    )

    def add_arguments(self, parser):
        parser.add_argument("--members", type=int, default=2000, help="Jumlah anggota (default 2000)")
        parser.add_argument("--transactions", type=int, default=2000, help="Jumlah transaksi akun utama (default 2000)")
        parser.add_argument("--reset", action="store_true", help="Hapus data seed sebelumnya lalu buat ulang")

    def _delete_seed(self):
        with db_transaction.atomic():
            users_deleted = User.objects.filter(username__startswith="loadtest_").delete()[0]
            trx_deleted = Transaction.objects.filter(trx_id__startswith="LOADTEST-").delete()[0]
            dep_deleted = Deposit.objects.filter(order_num__startswith="LOADTEST-").delete()[0]
        self.stdout.write(self.style.WARNING(
            f"Deleted seed data: users={users_deleted}, transactions={trx_deleted}, deposits={dep_deleted}"
        ))

    def handle(self, *args, **options):
        members = max(0, int(options["members"]))
        trx_total = max(0, int(options["transactions"]))
        password_hash = make_password(SEED_PASSWORD)

        if options["reset"]:
            self._delete_seed()
        elif User.objects.filter(username=MAIN_USERNAME).exists():
            self.stdout.write(self.style.WARNING(
                "Seed data sudah ada. Jalankan ulang dengan --reset untuk membuat ulang."
            ))
            return

        with db_transaction.atomic():
            main = User.objects.create(
                username=MAIN_USERNAME,
                phone=MAIN_PHONE,
                email=MAIN_EMAIL,
                full_name="Load Test Main",
                password=password_hash,
                referral_code="LDTESTMAIN",
                balance=Decimal("1000000000.00"),
                balance_deposit=Decimal("500000000.00"),
                balance_hold=Decimal("0.00"),
                balance_cashback=Decimal("250000.00"),
                is_staff=False,
                is_superuser=False,
            )

            # Anggota bertingkat 4 level di bawah akun utama
            if members <= 4:
                sizes = [1] * members
            else:
                l1 = members * 40 // 100
                l2 = members * 30 // 100
                l3 = members * 20 // 100
                sizes = [l1, l2, l3, members - l1 - l2 - l3]

            members_by_level = []
            parents = [main]
            idx = 0
            for level_size in sizes:
                if level_size <= 0:
                    continue
                batch = []
                for _ in range(level_size):
                    idx += 1
                    batch.append(User(
                        username=f"{MEMBER_PREFIX}{idx}",
                        phone=f"0899{idx:08d}",
                        email=f"loadtest.member.{idx}@example.com",
                        full_name=f"Load Test Member {idx}",
                        password=password_hash,
                        referral_by=parents[idx % len(parents)],
                        referral_code=f"LDT{idx:07d}",
                        balance=Decimal("100000.00"),
                    ))
                User.objects.bulk_create(batch, batch_size=500)
                members_by_level.append(batch)
                parents = batch

            all_members = [u for batch in members_by_level for u in batch]

            # 1 deposit COMPLETED + Deposit row per anggota
            if all_members:
                mbr_trx = [
                    Transaction(
                        user=member,
                        trx_id=f"{MBR_TRX_MARKER}{i:06d}",
                        type="DEPOSIT",
                        amount=Decimal("100000") + Decimal((i % 10) * 50000),
                        description="[LOAD_TEST] deposit member",
                        status="COMPLETED",
                        wallet_type="BALANCE",
                    )
                    for i, member in enumerate(all_members, start=1)
                ]
                Transaction.objects.bulk_create(mbr_trx, batch_size=500)
                Deposit.objects.bulk_create([
                    Deposit(
                        user=member,
                        gateway="QRIS",
                        order_num=f"{DEP_MARKER}MBR-{i:06d}",
                        amount=trx.amount,
                        wallet_type="BALANCE",
                        status="COMPLETED",
                        transaction=trx,
                    )
                    for i, (member, trx) in enumerate(zip(all_members, mbr_trx), start=1)
                ], batch_size=500)

            # Banyak transaksi untuk akun utama (campuran type & status)
            main_trx = [
                Transaction(
                    user=main,
                    trx_id=f"{TRX_MARKER}{i:06d}",
                    type=TRX_TYPES[(i - 1) % len(TRX_TYPES)],
                    amount=Decimal("50000") + Decimal((i % 20) * 25000),
                    description=f"[LOAD_TEST] main transaction #{i}",
                    status=TRX_STATUSES[(i - 1) % len(TRX_STATUSES)],
                    wallet_type="BALANCE",
                )
                for i in range(1, trx_total + 1)
            ]
            Transaction.objects.bulk_create(main_trx, batch_size=500)

            dep_rows, wd_rows = [], []
            for i, trx in enumerate(main_trx, start=1):
                if trx.type == "DEPOSIT":
                    dep_rows.append(Deposit(
                        user=main,
                        gateway=DEPOSIT_GATEWAYS[(i - 1) % len(DEPOSIT_GATEWAYS)],
                        order_num=f"{DEP_MARKER}{i:06d}",
                        amount=trx.amount,
                        wallet_type="BALANCE",
                        status=trx.status,
                        transaction=trx,
                    ))
                elif trx.type == "WITHDRAW":
                    wd_rows.append(Withdrawal(
                        user=main,
                        amount=trx.amount,
                        fee=Decimal("0.00"),
                        net_amount=trx.amount,
                        status=trx.status,
                        transaction=trx,
                    ))
            if dep_rows:
                Deposit.objects.bulk_create(dep_rows, batch_size=500)
            if wd_rows:
                Withdrawal.objects.bulk_create(wd_rows, batch_size=500)

        # Sebar tanggal transaksi 90 hari ke belakang biar filter tanggal bisa dites
        with connection.cursor() as cur:
            cur.execute(
                "UPDATE transactions SET created_at = NOW() - (random() * interval '90 days') "
                "WHERE trx_id LIKE %s",
                ["LOADTEST-%"],
            )
            cur.execute(
                "UPDATE deposits SET created_at = NOW() - (random() * interval '90 days') "
                "WHERE order_num LIKE %s",
                ["LOADTEST-%"],
            )
            cur.execute(
                "UPDATE withdrawals SET created_at = NOW() - (random() * interval '90 days') "
                "WHERE transaction_id IN (SELECT id FROM transactions WHERE trx_id LIKE %s)",
                ["LOADTEST-%"],
            )

        self.stdout.write(self.style.SUCCESS(
            f"Seed selesai: main_user={MAIN_USERNAME}, members={len(all_members)}, "
            f"main_transactions={len(main_trx)}, deposits={len(dep_rows)}"
        ))
        self.stdout.write(self.style.SUCCESS(
            f"Login akun utama: phone={MAIN_PHONE} / password={SEED_PASSWORD}"
        ))
        self.stdout.write(
            f"Semua anggota juga bisa login dengan password={SEED_PASSWORD} (phone 0899xxxxxxxx)"
        )
