"""Tests for mm_cli.mt940: the statement file mm writes from MoneyMoney's data."""

from datetime import date
from decimal import Decimal

import pytest

from mm_cli.models import Account, Transaction
from mm_cli.mt940 import Mt940Error, account_identification, build_statement

IBAN = "DE89370400440532013000"


def account(**changes) -> Account:
    values = {
        "id": "uuid-giro",
        "name": "Girokonto",
        "account_number": IBAN,
        "bank_name": "Testbank",
        "balance": Decimal("1000.00"),
    }
    return Account(**{**values, **changes})


def tx(tx_id: int, day: date, amount: str, **changes) -> Transaction:
    values = {
        "id": str(tx_id),
        "account_id": "uuid-giro",
        "booking_date": day,
        "value_date": day,
        "amount": Decimal(amount),
        "currency": "EUR",
        "name": "Example GmbH",
        "purpose": "Invoice 1",
    }
    return Transaction(**{**values, **changes})


def fields(data: bytes) -> list[str]:
    """The file's fields with their continuation lines joined, as a reader sees them."""
    out: list[str] = []
    for line in data.decode("latin-1").split("\r\n"):
        if line.startswith(":") or line == "-" or not out:
            out.append(line)
        else:
            out[-1] += line
    return out


def test_statement_per_day_with_balances_counted_back_from_the_account_balance() -> None:
    transactions = [
        tx(4, date(2026, 12, 4), "-50.00"),  # after the export's last day
        tx(3, date(2026, 12, 2), "200.00", value_date=date(2026, 12, 3), booking_text="Gutschrift"),
        tx(
            2,
            date(2026, 12, 1),
            "-30.50",
            booking_text="Lastschrift",
            category_path="Büro\\Miete",
            counterparty_iban="DE02120300000000202051",
            counterparty_bank_code="BYLADEM1001",
        ),
        tx(1, date(2026, 12, 1), "-19.50", name="", purpose=""),
    ]

    data = build_statement(account(), transactions, last_day=date(2026, 12, 2))

    assert data.decode("latin-1") == (
        "\r\n:20:STARTUMS\r\n:25:37040044/0532013000\r\n:28C:0"
        "\r\n:60F:C261201EUR900,00"
        "\r\n:61:2612011201DR19,50NMSCNONREF"
        "\r\n:86:835"
        "\r\n:61:2612011201DR30,50NMSCNONREF"
        "\r\n:86:105?00Lastschrift?20Invoice 1, Kategorie: Büro ?21- Miete?30B"
        "\r\nYLADEM1001?31DE02120300000000202051?32Example GmbH"
        "\r\n:62F:C261201EUR850,00\r\n-"
        "\r\n:20:STARTUMS\r\n:25:37040044/0532013000\r\n:28C:0"
        "\r\n:60F:C261202EUR850,00"
        "\r\n:61:2612031202CR200,00NMSCNONREF"
        "\r\n:86:166?00Gutschrift?20Invoice 1?32Example GmbH"
        "\r\n:62F:C261202EUR1050,00\r\n-"
    )


def test_include_pending_writes_them_and_runs_them_through_the_balances() -> None:
    transactions = [
        tx(1, date(2026, 12, 1), "-100.00"),
        tx(2, date(2026, 12, 1), "-7.00", booked=False),
    ]

    data = build_statement(account(), transactions, include_pending=True)

    assert [f for f in fields(data) if f[:5] in (":60F:", ":61:2", ":62F:")] == [
        ":60F:C261201EUR1100,00",
        ":61:2612011201DR100,00NMSCNONREF",
        ":61:2612011201DR7,00NMSCNONREF",
        ":62F:C261201EUR993,00",
    ]


def test_overdrawn_balance_is_a_debit_balance() -> None:
    data = build_statement(account(balance=Decimal("-20.00")), [tx(1, date(2026, 12, 1), "-5.00")])

    assert ":60F:D261201EUR15,00" in fields(data)
    assert ":62F:D261201EUR20,00" in fields(data)


def test_transfer_code_follows_the_direction() -> None:
    transactions = [
        tx(1, date(2026, 12, 1), "-1.00", booking_text="Überweisung"),
        tx(2, date(2026, 12, 1), "1.00", booking_text="Überweisung"),
    ]

    details = [f for f in fields(build_statement(account(), transactions)) if f.startswith(":86:")]

    assert [d[:19] for d in details] == [":86:116?00Überweisu", ":86:166?00Überweisu"]


def test_long_text_is_cut_into_subfields_and_lines_a_reader_joins_again() -> None:
    purpose = "A" * 27 + "B" * 27 + "C" * 5
    data = build_statement(
        account(), [tx(1, date(2026, 12, 1), "-1.00", purpose=purpose, name="N" * 30)]
    )

    assert max(len(line) for line in data.decode("latin-1").split("\r\n")) == 65
    assert f":86:835?20{'A' * 27}?21{'B' * 27}?22CCCCC?32{'N' * 27}?33NNN" in fields(data)


def test_text_cannot_start_a_subfield_or_leave_latin_1() -> None:
    data = build_statement(
        account(), [tx(1, date(2026, 12, 1), "-1.00", purpose="Why?20 now\nŁódź", name="")]
    )

    assert ":86:835?20Why.20 now .ód." in fields(data)


@pytest.mark.parametrize("ending", ["-", ":62F:C261201EUR0,00"])
def test_a_line_break_never_yields_a_line_read_as_statement_end_or_field(ending: str) -> None:
    # The field is 10 characters up to the purpose; the text is sized so that
    # an unguarded break at column 65 would start a line with ``ending``.
    purpose = "x" * 27 + "y" * 21
    name = "z" + ending
    transactions = [tx(1, date(2026, 12, 1), "-1.00", purpose=purpose, name=name)]

    data = build_statement(account(), transactions)

    lines = data.decode("latin-1").split("\r\n")
    start = lines.index(next(line for line in lines if line.startswith(":86:")))
    continuation = lines[start + 1]
    assert not continuation.startswith(":62F:") and continuation != "-"
    assert f":86:835?20{'x' * 27}?21{'y' * 21}?32z{ending}" in fields(data)


def test_account_without_a_reported_balance_is_refused() -> None:
    with pytest.raises(Mt940Error, match="no balance"):
        build_statement(account(balance_reported=False), [tx(1, date(2026, 12, 1), "-1.00")])


def test_amount_with_fractions_of_a_cent_is_refused() -> None:
    with pytest.raises(Mt940Error, match="cent"):
        build_statement(account(), [tx(1, date(2026, 12, 1), "-1.005")])


def test_credit_card_number_is_padded_behind_a_zero_bank_code() -> None:
    assert account_identification(account(account_number="XXX-12345")) == "00000000/0000012345"


def test_account_without_a_number_is_refused() -> None:
    with pytest.raises(Mt940Error, match="account number"):
        account_identification(account(account_number="user@example.com"))
