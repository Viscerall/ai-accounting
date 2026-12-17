"""Deterministic calculation engine for POS transactions.

This is the ONLY place where money math happens. AI never computes numbers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


@dataclass(slots=True, frozen=True)
class PaymentSettlement:
    method: str
    acquirer: str | None
    gross_amount: Decimal
    mdr_rate: Decimal
    mdr_fee: Decimal
    net_settlement: Decimal
    change: Decimal


@dataclass(slots=True, frozen=True)
class CalculationResult:
    invoice_no: str
    business_date: str
    gross_sales: Decimal
    line_discounts: Decimal
    bill_discount: Decimal
    net_sales: Decimal
    dpp: Decimal
    service_charge: Decimal
    tax: Decimal
    total_due: Decimal
    total_paid: Decimal
    change_due: Decimal
    payments: tuple[PaymentSettlement, ...]


class ValidationError(ValueError):
    pass


def _q2(x: Decimal) -> Decimal:
    """Quantize to 2 decimal places using ROUND_HALF_UP (Indonesian standard)."""
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


#: Metode bayar yang punya mapping akun. Metode lain DITOLAK, bukan diam-diam
#: dimasukkan ke Piutang EDC — tambahkan mapping-nya dulu di mapping_rules.
KNOWN_METHODS = frozenset({"CASH", "QRIS", "DEBIT", "CREDIT", "EDC"})
#: Batas atas MDR yang masuk akal. MDR riil di Indonesia < 3%; di atas 10%
#: hampir pasti salah ketik (mis. 0.7 padahal maksudnya 0.7%).
MAX_MDR_RATE = Decimal("0.10")


def _dec(value, field: str, default=None) -> Decimal:
    """Ubah angka dari payload jadi Decimal; tolak teks/NaN/Infinity/bool."""
    if value is None:
        if default is None:
            raise ValidationError(f"{field} wajib diisi")
        value = default
    if isinstance(value, bool):
        raise ValidationError(f"{field} harus angka, bukan {value!r}")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValidationError(f"{field} bukan angka yang valid: {value!r}") from None
    if not d.is_finite():
        raise ValidationError(f"{field} bukan angka yang valid: {value!r}")
    return d


def _rate(value, field: str, *, upper: Decimal = Decimal("1")) -> Decimal:
    r = _dec(value, field)
    if r < 0 or r >= upper:
        raise ValidationError(f"{field} harus antara 0 dan {upper} (desimal, mis. 0.10 = 10%), dapat {value!r}")
    return r


def calculate(payload: dict) -> CalculationResult:
    """Compute exact amounts from a canonical transaction payload.

    Args:
        payload: Canonical format with keys:
            - invoice_no (str)
            - business_date (str, YYYY-MM-DD) — wajib
            - tax (dict) — wajib:
                - pb1_rate (number) — wajib, e.g. 0.10. Tidak ada default diam-diam.
                - service_charge_rate (number, optional) — e.g. 0.05
                - tax_inclusive (bool, optional) — default False
            - lines (list[dict]):
                - item_name (str)
                - qty (number > 0)
                - unit_price (number >= 0)
                - line_discount (number >= 0, optional) — nominal per baris
            - bill_discount (number >= 0, optional)
            - payments (list[dict]):
                - method (str): "CASH" | "QRIS" | "DEBIT" | "CREDIT" | "EDC"
                - gross_amount (number >= 0): amount tendered/charged
                - mdr_rate (number, optional): MDR fee rate for non-cash (0 – 0.10)
                - acquirer (str, optional)

    Returns:
        CalculationResult with all amounts quantized to 2dp.

    Raises:
        ValidationError kalau payload tidak valid atau pembayaran tidak pas.
    """
    if not isinstance(payload, dict):
        raise ValidationError("Payload transaksi harus berupa object JSON")

    # ---- tanggal bisnis
    raw_date = payload.get("business_date")
    try:
        date.fromisoformat(str(raw_date))
    except (TypeError, ValueError):
        raise ValidationError(f"business_date wajib format YYYY-MM-DD, dapat {raw_date!r}") from None

    # ---- parse lines
    lines = payload.get("lines") or []
    if not isinstance(lines, list) or not lines:
        raise ValidationError("Tidak ada item transaksi (lines kosong)")

    gross_sales = Decimal("0")
    line_discounts = Decimal("0")

    for i, line in enumerate(lines, 1):
        if not isinstance(line, dict):
            raise ValidationError(f"lines[{i}] harus object")
        qty = _dec(line.get("qty"), f"lines[{i}].qty", default=1)
        unit_price = _dec(line.get("unit_price"), f"lines[{i}].unit_price")
        disc = _dec(line.get("line_discount"), f"lines[{i}].line_discount", default=0)
        if qty <= 0:
            raise ValidationError(
                f"lines[{i}].qty harus > 0 (dapat {qty}). Refund/void belum didukung di jalur ini."
            )
        if unit_price < 0:
            raise ValidationError(f"lines[{i}].unit_price tidak boleh negatif (dapat {unit_price})")
        if disc < 0:
            raise ValidationError(f"lines[{i}].line_discount tidak boleh negatif (dapat {disc})")
        line_gross = qty * unit_price
        if disc > line_gross:
            raise ValidationError(
                f"lines[{i}].line_discount ({disc}) melebihi nilai baris ({line_gross})"
            )
        gross_sales += line_gross
        line_discounts += disc

    bill_discount = _dec(payload.get("bill_discount"), "bill_discount", default=0)
    if bill_discount < 0:
        raise ValidationError(f"bill_discount tidak boleh negatif (dapat {bill_discount})")
    net_sales = _q2(gross_sales - line_discounts - bill_discount)
    if net_sales < 0:
        raise ValidationError(
            f"Diskon ({_q2(line_discounts + bill_discount)}) melebihi penjualan ({_q2(gross_sales)})"
        )

    # ---- tax & service charge
    tax_cfg = payload.get("tax")
    if not isinstance(tax_cfg, dict) or tax_cfg.get("pb1_rate") is None:
        raise ValidationError(
            "tax.pb1_rate wajib diisi (mis. 0.10, atau 0 kalau memang tidak kena PB1)"
        )
    pb1_rate = _rate(tax_cfg["pb1_rate"], "tax.pb1_rate")
    sc_rate = _rate(tax_cfg.get("service_charge_rate", 0), "tax.service_charge_rate")
    tax_inclusive = tax_cfg.get("tax_inclusive", False)
    if not isinstance(tax_inclusive, bool):
        # "false" (string) itu truthy di Python — jangan sampai jadi inklusif diam-diam.
        raise ValidationError(f"tax.tax_inclusive harus true/false, dapat {tax_inclusive!r}")

    if tax_inclusive:
        divisor = Decimal("1") + pb1_rate + sc_rate
        dpp = _q2(net_sales / divisor)
        service_charge = _q2(dpp * sc_rate)
        tax = _q2(dpp * pb1_rate)
    else:
        dpp = net_sales
        service_charge = _q2(dpp * sc_rate)
        tax = _q2(dpp * pb1_rate)

    total_due = _q2(dpp + service_charge + tax)

    # ---- payments
    raw_payments = payload.get("payments") or []
    if not isinstance(raw_payments, list) or not raw_payments:
        raise ValidationError("Tidak ada metode pembayaran (payments kosong)")

    non_cash_gross = Decimal("0")
    cash_gross = Decimal("0")
    settlements: list[PaymentSettlement] = []

    for i, p in enumerate(raw_payments, 1):
        if not isinstance(p, dict):
            raise ValidationError(f"payments[{i}] harus object")
        method = str(p.get("method") or "CASH").strip().upper()
        if method not in KNOWN_METHODS:
            raise ValidationError(
                f"payments[{i}].method '{method}' belum punya mapping akun. "
                f"Pilihan: {', '.join(sorted(KNOWN_METHODS))}."
            )
        gross = _dec(p.get("gross_amount"), f"payments[{i}].gross_amount")
        if gross < 0:
            raise ValidationError(f"payments[{i}].gross_amount tidak boleh negatif (dapat {gross})")
        acquirer = p.get("acquirer")

        if method == "CASH":
            cash_gross += gross
            settlements.append(
                PaymentSettlement(
                    method="CASH",
                    acquirer=None,
                    gross_amount=gross,
                    mdr_rate=Decimal("0"),
                    mdr_fee=Decimal("0"),
                    net_settlement=Decimal("0"),  # filled after change calc
                    change=Decimal("0"),
                )
            )
        else:
            # QRIS, DEBIT, CREDIT, EDC
            mdr_rate = _rate(p.get("mdr_rate", 0), f"payments[{i}].mdr_rate", upper=MAX_MDR_RATE)
            non_cash_gross += gross
            mdr_fee = _q2(gross * mdr_rate)
            net = _q2(gross - mdr_fee)
            settlements.append(
                PaymentSettlement(
                    method=method,
                    acquirer=acquirer,
                    gross_amount=gross,
                    mdr_rate=mdr_rate,
                    mdr_fee=mdr_fee,
                    net_settlement=net,
                    change=Decimal("0"),
                )
            )

    # ---- validate payment coverage
    # cash applied = total_due - non_cash_gross
    cash_needed = total_due - non_cash_gross
    if cash_needed < 0:
        raise ValidationError(
            f"Total non-cash ({non_cash_gross:.2f}) melebihi total tagihan ({total_due:.2f})"
        )

    if cash_gross < cash_needed:
        raise ValidationError(
            f"Uang cash kurang: dibutuhkan {cash_needed:.2f}, diterima {cash_gross:.2f}"
        )

    cash_change = _q2(cash_gross - cash_needed)

    # Kembalian dibagi SEKALI ke pembayaran cash (mulai dari yang terakhir),
    # bukan dipotong dari tiap pembayaran cash. Total net cash = cash_needed.
    remaining = cash_change
    allocated: dict[int, Decimal] = {}
    for idx in range(len(settlements) - 1, -1, -1):
        s = settlements[idx]
        if s.method != "CASH" or remaining <= 0:
            continue
        take = min(s.gross_amount, remaining)
        allocated[idx] = take
        remaining -= take

    final_settlements = []
    for idx, s in enumerate(settlements):
        if s.method == "CASH":
            change = allocated.get(idx, Decimal("0"))
            final_settlements.append(
                PaymentSettlement(
                    method="CASH",
                    acquirer=None,
                    gross_amount=s.gross_amount,
                    mdr_rate=Decimal("0"),
                    mdr_fee=Decimal("0"),
                    net_settlement=_q2(s.gross_amount - change),
                    change=_q2(change),
                )
            )
        else:
            final_settlements.append(s)

    total_paid = _q2(non_cash_gross + cash_needed)

    return CalculationResult(
        invoice_no=payload.get("invoice_no", ""),
        business_date=payload.get("business_date", ""),
        gross_sales=_q2(gross_sales),
        line_discounts=_q2(line_discounts),
        bill_discount=_q2(bill_discount),
        net_sales=net_sales,
        dpp=dpp,
        service_charge=service_charge,
        tax=tax,
        total_due=total_due,
        total_paid=total_paid,
        change_due=cash_change,
        payments=tuple(final_settlements),
    )
