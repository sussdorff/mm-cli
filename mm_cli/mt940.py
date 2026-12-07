"""Write an MT940 statement file from MoneyMoney's transaction data.

MoneyMoney writes its own MT940 export into its app container, which macOS
keeps other processes out of, and includes transactions the bank has not
booked yet. This module builds the same file layout from the plist export:
one statement per booking day, a structured ``:86:`` field, CRLF line ends
and Latin-1 text.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from itertools import groupby

from mm_cli.models import Account, Transaction

LINE_WIDTH = 65
SUBFIELD_WIDTH = 27
CENT = Decimal("0.01")

# Business transaction codes MoneyMoney writes for a booking text, as (debit, credit).
BUSINESS_CODES = {
    "Lastschrift": ("105", "105"),
    "Kartenzahlung": ("106", "106"),
    "Überweisung": ("116", "166"),
    "Kontoabrechnung": ("116", "166"),
    "Dauerauftrag": ("117", "117"),
    "Gutschrift": ("166", "166"),
    "Korrekturgutschrift": ("805", "805"),
}
CODE_WITHOUT_BOOKING_TEXT = "835"
CODE_FOR_OTHER_BOOKING_TEXT = "805"


class Mt940Error(Exception):
    """The transactions cannot be written as a statement with true balances."""


def _cents(value: Decimal, what: str) -> Decimal:
    """The amount in whole cents; the file has no place for more."""
    cents = value.quantize(CENT)
    if cents != value:
        raise Mt940Error(f"{what} {value} holds fractions of a cent.")
    return cents


def _amount(value: Decimal) -> str:
    return f"{abs(value):.2f}".replace(".", ",")


def _balance(tag: str, value: Decimal, day: date, currency: str) -> str:
    mark = "D" if value < 0 else "C"
    return f":{tag}:{mark}{day:%y%m%d}{currency}{_amount(value)}"


def _clean(text: str) -> str:
    """Text as a subfield can hold it: one line, and no ``?``, which starts a subfield."""
    latin = text.encode("latin-1", errors="replace").decode("latin-1")
    return " ".join(latin.split()).replace("?", ".")


def _chunks(text: str, keys: list[str]) -> str:
    parts = [text[start : start + SUBFIELD_WIDTH] for start in range(0, len(text), SUBFIELD_WIDTH)]
    return "".join(f"?{key}{part}" for key, part in zip(keys, parts, strict=False))


def purpose_text(transaction: Transaction) -> str:
    """The purpose as MoneyMoney exports it: the bank's text, then the category."""
    parts = [transaction.purpose]
    if transaction.category_path:
        parts.append("Kategorie: " + transaction.category_path.replace("\\", " - "))
    return _clean(", ".join(part for part in parts if part))


def _detail_field(transaction: Transaction) -> str:
    """The ``:86:`` field: code, booking text, purpose, counterparty bank, account and name."""
    booking_text = _clean(transaction.booking_text)
    if not booking_text:
        code = CODE_WITHOUT_BOOKING_TEXT
    else:
        debit, credit = BUSINESS_CODES.get(
            booking_text, (CODE_FOR_OTHER_BOOKING_TEXT, CODE_FOR_OTHER_BOOKING_TEXT)
        )
        code = debit if transaction.amount < 0 else credit
    purpose_keys = [f"2{n}" for n in range(10)] + [f"6{n}" for n in range(4)]
    field = f":86:{code}"
    if booking_text:
        field += f"?00{booking_text[:SUBFIELD_WIDTH]}"
    field += _chunks(purpose_text(transaction), purpose_keys)
    if transaction.counterparty_bank_code:
        field += f"?30{_clean(transaction.counterparty_bank_code)}"
    if transaction.counterparty_iban:
        field += f"?31{_clean(transaction.counterparty_iban)}"
    field += _chunks(_clean(transaction.name), ["32", "33"])
    return field


# A continuation line a reader would take for the end of the statement or for a new field.
MISREAD_LINE = re.compile(r"-\s*$|:\d{2}[A-Z]?:")


def _wrap(field: str) -> list[str]:
    """Break a field into lines; a reader joins them again, so the break may move."""
    lines = []
    while field:
        width = LINE_WIDTH
        while MISREAD_LINE.match(field[width:]):
            width -= 1
        lines.append(field[:width])
        field = field[width:]
    return lines


def account_identification(account: Account) -> str:
    """Bank code and account number for ``:25:``, as MoneyMoney writes them.

    A German IBAN gives both. Any other account number, a credit card's for
    one, gives its digits padded to ten places behind a bank code of zeros.
    """
    number = account.account_number.replace(" ", "")
    if len(number) == 22 and number[:2] == "DE" and number[2:].isdigit():
        return f"{number[4:12]}/{number[12:]}"
    digits = "".join(char for char in number if char.isdigit())
    if not digits:
        raise Mt940Error(f"Account '{account.name}' has no account number to identify it by.")
    return f"00000000/{digits.zfill(10)}"


def build_statement(
    account: Account,
    transactions: list[Transaction],
    *,
    last_day: date | None = None,
    include_pending: bool = False,
) -> bytes:
    """Return the MT940 file for one account.

    ``transactions`` are the account's transactions from the export's first
    day up to now. The account balance MoneyMoney reports is the balance
    after the last booked one, so the closing balance of ``last_day`` is that
    balance less every booked transaction after it, and each opening balance
    follows from the lines. Transactions the bank has not booked are left
    out; with ``include_pending`` they are written and run through the
    balances, which then no longer are the bank's.

    Raises:
        Mt940Error: MoneyMoney reports no balance for the account, a
            transaction is in another currency than the account
            or an amount holds fractions of a cent, so no balance of the
            account can be stated.
    """
    if not account.balance_reported:
        raise Mt940Error(
            f"MoneyMoney reports no balance for account '{account.name}', "
            "so the statement's balances cannot be stated."
        )
    foreign = {tx.currency for tx in transactions} - {account.currency}
    if foreign:
        raise Mt940Error(
            f"Account '{account.name}' is kept in {account.currency} but holds transactions in "
            f"{', '.join(sorted(foreign))}; an MT940 statement needs one currency."
        )

    def in_range(tx: Transaction) -> bool:
        return last_day is None or tx.booking_date <= last_day

    amounts = {id(tx): _cents(tx.amount, "The transaction amount") for tx in transactions}
    balance = _cents(account.balance, "The account balance") - sum(
        (amounts[id(tx)] for tx in transactions if tx.booked), Decimal(0)
    )
    rows = [tx for tx in transactions if in_range(tx) and (tx.booked or include_pending)]
    # MoneyMoney writes a day's transactions in the order of their numeric ids.
    rows.sort(key=lambda tx: (tx.booking_date, int(tx.id) if tx.id.isdigit() else 0))

    statements: list[str] = []
    for day, day_rows in groupby(rows, key=lambda tx: tx.booking_date):
        lines = [
            ":20:STARTUMS",
            f":25:{account_identification(account)}",
            ":28C:0",
            _balance("60F", balance, day, account.currency),
        ]
        for tx in day_rows:
            amount = amounts[id(tx)]
            mark = "D" if amount < 0 else "C"
            lines.append(
                f":61:{tx.value_date:%y%m%d}{day:%m%d}{mark}{account.currency[-1]}"
                f"{_amount(amount)}NMSCNONREF"
            )
            lines += _wrap(_detail_field(tx))
            balance += amount
        lines += [_balance("62F", balance, day, account.currency), "-"]
        statements.append("".join("\r\n" + line for line in lines))
    return "".join(statements).encode("latin-1")
