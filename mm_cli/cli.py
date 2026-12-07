"""Main CLI entrypoint for mm-cli."""

import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import typer

from mm_cli import __version__
from mm_cli.analysis import (
    compute_balance_history,
    compute_cashflow,
    compute_merchant_summary,
    compute_spending,
    compute_top_customers,
    detect_recurring,
    extract_transfers,
    filter_transfers,
    get_previous_period,
    get_transfer_category_ids,
    resolve_period,
)
from mm_cli.applescript import (
    EXPORT_FORMATS,
    AppleScriptError,
    MoneyMoneyLockedError,
    MoneyMoneyNotRunningError,
    create_bank_transfer,
    export_accounts,
    export_categories,
    export_portfolio,
    export_transactions,
    find_category_by_name,
    set_transaction_category,
    set_transaction_checkmark,
    set_transaction_comment,
    validate_iban,
)
from mm_cli.config import Config, load_config, write_config
from mm_cli.models import Account, CategoryType, CategoryUsage
from mm_cli.mt940 import Mt940Error, account_identification, build_statement
from mm_cli.output import (
    OutputFormat,
    console,
    output_accounts,
    output_balance_history,
    output_cashflow,
    output_categories,
    output_category_usage,
    output_merchants,
    output_portfolio,
    output_recurring,
    output_spending,
    output_suggestions,
    output_top_customers,
    output_transactions,
    print_error,
    print_info,
    print_success,
    print_warning,
)
from mm_cli.rules import suggest_rules

app = typer.Typer(
    name="mm",
    help="CLI for MoneyMoney macOS app - manage accounts, transactions and categories",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _account_group_names(account: Account) -> list[str]:
    """Return every group name that should be considered for account filtering."""
    groups = account.group_path[:]
    if account.group and account.group not in groups:
        groups.append(account.group)
    return groups


def _is_account_excluded(account: Account, excluded_groups: set[str]) -> bool:
    """Return whether the account is nested under an excluded group."""
    return any(group.lower() in excluded_groups for group in _account_group_names(account))


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"mm-cli version {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            help="Show version and exit",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
    no_color: Annotated[
        bool,
        typer.Option("--no-color", help="Disable ANSI color codes", is_eager=True),
    ] = False,
) -> None:
    """CLI for MoneyMoney macOS app."""
    from mm_cli.output import configure_output

    configure_output(no_color=no_color)


def handle_applescript_error(e: Exception) -> None:
    """Handle AppleScript errors with user-friendly messages."""
    if isinstance(e, MoneyMoneyNotRunningError):
        print_error("MoneyMoney is not running. Please start the application first.")
        raise typer.Exit(1)
    elif isinstance(e, MoneyMoneyLockedError):
        print_error("MoneyMoney is locked. Please unlock it first.")
        raise typer.Exit(1)
    elif isinstance(e, AppleScriptError):
        print_error(f"MoneyMoney error: {e}")
        raise typer.Exit(1)
    else:
        print_error(f"Unexpected error: {e}")
        raise typer.Exit(1)


def parse_date(date_str: str) -> date:
    """Parse a date string in YYYY-MM-DD format."""
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError as e:
        print_error(f"Invalid date format: {date_str}. Use YYYY-MM-DD.")
        raise typer.Exit(1) from e


@app.command()
def version(
    format: Annotated[
        str | None,
        typer.Option("--format", "-f", help="Output format: json"),
    ] = None,
) -> None:
    """Show version information."""
    if format == "json":
        import json as _json

        print(_json.dumps({"version": __version__}))
    else:
        typer.echo(f"mm-cli version {__version__}")


@app.command()
def accounts(
    format: Annotated[
        OutputFormat,
        typer.Option("--format", "-f", help="Output format"),
    ] = OutputFormat.TABLE,
    hierarchy: Annotated[
        bool,
        typer.Option("--hierarchy", help="Grouped display with section headers and subtotals"),
    ] = False,
    active: Annotated[
        bool,
        typer.Option("--active", help="Only active accounts (excludes groups from 'mm init')"),
    ] = False,
    group: Annotated[
        list[str] | None,
        typer.Option("--group", "-g", help="Filter by account group (repeatable)"),
    ] = None,
) -> None:
    """List all accounts from MoneyMoney."""
    try:
        accs = export_accounts()

        # Filter by active (exclude groups configured via 'mm init')
        if active:
            cfg = load_config()
            excluded_lower = {g.lower() for g in cfg.excluded_groups}
            accs = [a for a in accs if not _is_account_excluded(a, excluded_lower)]

        # Filter by group name(s)
        if group:
            group_lower = [g.lower() for g in group]
            accs = [a for a in accs if a.group.lower() in group_lower]

        if not accs:
            print_warning("No accounts found matching the criteria.")
            return

        output_accounts(accs, format, hierarchy=hierarchy)
    except Exception as e:
        handle_applescript_error(e)


@app.command()
def categories(
    format: Annotated[
        OutputFormat,
        typer.Option("--format", "-f", help="Output format"),
    ] = OutputFormat.TABLE,
) -> None:
    """List all categories from MoneyMoney."""
    try:
        cats = export_categories()
        output_categories(cats, format)
    except Exception as e:
        handle_applescript_error(e)


@app.command()
def transactions(
    account: Annotated[
        str | None,
        typer.Option("--account", "-a", help="Filter by account ID or IBAN"),
    ] = None,
    group: Annotated[
        list[str] | None,
        typer.Option("--group", "-g", help="Filter by account group (repeatable)"),
    ] = None,
    from_date: Annotated[
        str | None,
        typer.Option("--from", "-f", help="Start date (YYYY-MM-DD)"),
    ] = None,
    to_date: Annotated[
        str | None,
        typer.Option("--to", "-t", help="End date (YYYY-MM-DD)"),
    ] = None,
    days: Annotated[
        int | None,
        typer.Option("--days", "-d", help="Number of days to look back (default: 14)"),
    ] = None,
    category: Annotated[
        str | None,
        typer.Option("--category", "-c", help="Filter by category name"),
    ] = None,
    uncategorized: Annotated[
        bool,
        typer.Option("--uncategorized", "-u", help="Show only uncategorized transactions"),
    ] = False,
    min_amount: Annotated[
        float | None,
        typer.Option("--min-amount", help="Minimum transaction amount (absolute value)"),
    ] = None,
    max_amount: Annotated[
        float | None,
        typer.Option("--max-amount", help="Maximum transaction amount (absolute value)"),
    ] = None,
    sort: Annotated[
        str | None,
        typer.Option("--sort", help="Sort by: date, amount, or name"),
    ] = None,
    reverse: Annotated[
        bool,
        typer.Option("--reverse", "-r", help="Reverse sort order"),
    ] = False,
    checkmark: Annotated[
        str | None,
        typer.Option("--checkmark", help="Filter by checkmark status: on or off"),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option("--limit", "-l", help="Limit output to N transactions"),
    ] = None,
    offset: Annotated[
        int | None,
        typer.Option("--offset", help="Skip first N transactions"),
    ] = None,
    count: Annotated[
        bool,
        typer.Option("--count", help="Output transaction count only"),
    ] = False,
    format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format"),
    ] = OutputFormat.TABLE,
    fields: Annotated[
        str | None,
        typer.Option("--fields", help="Comma-separated field names for JSON output"),
    ] = None,
) -> None:
    """List transactions with optional filtering.

    Defaults to the last 14 days if no date range is specified.
    Use --days to change the lookback period, or --from/--to for exact dates.
    """
    # Validate --sort value
    if sort is not None and sort not in ("date", "amount", "name"):
        print_error(f"Invalid sort field: {sort}. Use 'date', 'amount', or 'name'.")
        raise typer.Exit(1)

    # Validate --checkmark value
    if checkmark is not None and checkmark not in ("on", "off"):
        print_error(f"Invalid checkmark value: {checkmark}. Use 'on' or 'off'.")
        raise typer.Exit(1)

    if days is not None and (from_date or to_date):
        print_error("Cannot use --days together with --from/--to.")
        raise typer.Exit(1)

    try:
        # Parse dates if provided
        start = parse_date(from_date) if from_date else None
        end = parse_date(to_date) if to_date else None

        # Apply --days shorthand (or default to 14 days when no dates given)
        if days is not None:
            start = date.today() - timedelta(days=days)
            end = date.today()
        elif start is None and end is None:
            start = date.today() - timedelta(days=14)
            end = date.today()

        # Export transactions
        txs = export_transactions(
            account_id=account,
            from_date=start,
            to_date=end,
        )

        # Apply group filter
        if group:
            all_accounts = export_accounts()
            group_lower = [g.lower() for g in group]
            filtered_accs = [a for a in all_accounts if a.group.lower() in group_lower]
            account_ids = (
                {a.id for a in filtered_accs}
                | {a.iban for a in filtered_accs if a.iban}
                | {a.account_number for a in filtered_accs if a.account_number}
            )
            txs = [tx for tx in txs if tx.account_id in account_ids]

        # Apply category filter
        if uncategorized:
            txs = [tx for tx in txs if not tx.category_name]
        elif category:
            category_lower = category.lower()
            txs = [
                tx for tx in txs if tx.category_name and category_lower in tx.category_name.lower()
            ]

        # Amount range filter
        if min_amount is not None:
            txs = [tx for tx in txs if abs(tx.amount) >= min_amount]
        if max_amount is not None:
            txs = [tx for tx in txs if abs(tx.amount) <= max_amount]

        # Checkmark filter
        if checkmark is not None:
            checked = checkmark == "on"
            txs = [tx for tx in txs if tx.checkmark == checked]

        if not txs:
            if count:
                print(0)
                return
            print_warning("No transactions found matching the criteria.")
            return

        # Sorting
        if sort:
            if sort == "date":
                txs.sort(key=lambda tx: tx.booking_date, reverse=reverse)
            elif sort == "amount":
                txs.sort(key=lambda tx: abs(tx.amount), reverse=not reverse)
            elif sort == "name":
                txs.sort(key=lambda tx: tx.name.lower(), reverse=reverse)
        elif reverse:
            txs.reverse()

        if offset:
            txs = txs[offset:]
        if limit:
            txs = txs[:limit]
        if count:
            print(len(txs))
            return

        field_list = [f.strip() for f in fields.split(",")] if fields else None
        output_transactions(txs, format, fields=field_list)

    except Exception as e:
        handle_applescript_error(e)


@app.command("category-usage")
def category_usage(
    from_date: Annotated[
        str | None,
        typer.Option("--from", "-f", help="Start date (YYYY-MM-DD)"),
    ] = None,
    to_date: Annotated[
        str | None,
        typer.Option("--to", "-t", help="End date (YYYY-MM-DD)"),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", help="Show top N categories"),
    ] = 20,
    format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format"),
    ] = OutputFormat.TABLE,
) -> None:
    """Show categories sorted by usage (transaction count)."""
    try:
        # Parse dates if provided
        start = parse_date(from_date) if from_date else None
        end = parse_date(to_date) if to_date else None

        # MoneyMoney's "export transactions" requires an account or a date range;
        # without either it fails with -1701. Default to the last 12 months.
        if start is None and end is None:
            start = date.today() - timedelta(days=365)
            end = date.today()

        # Get transactions
        txs = export_transactions(from_date=start, to_date=end)

        # Get categories for type info
        cats = export_categories()
        cat_types = {cat.id: cat.category_type for cat in cats}

        # Aggregate by category
        usage_map: dict[str, dict] = defaultdict(
            lambda: {"count": 0, "total": Decimal("0"), "name": "", "type": CategoryType.EXPENSE}
        )

        for tx in txs:
            if tx.category_id:
                key = tx.category_id
                usage_map[key]["count"] += 1
                usage_map[key]["total"] += tx.amount
                usage_map[key]["name"] = tx.category_name or "Unknown"
                usage_map[key]["type"] = cat_types.get(key, CategoryType.EXPENSE)

        # Convert to CategoryUsage objects and sort
        usage_list = [
            CategoryUsage(
                category_id=cat_id,
                category_name=data["name"],
                transaction_count=data["count"],
                total_amount=data["total"],
                category_type=data["type"],
            )
            for cat_id, data in usage_map.items()
        ]

        # Sort by transaction count descending
        usage_list.sort(key=lambda u: u.transaction_count, reverse=True)

        # Apply limit
        if limit > 0:
            usage_list = usage_list[:limit]

        if not usage_list:
            print_warning("No categorized transactions found.")
            return

        output_category_usage(usage_list, format)

    except Exception as e:
        handle_applescript_error(e)


def _export_statement(
    account: str | None,
    start: date | None,
    end: date | None,
    output: str | None,
    include_pending: bool,
) -> None:
    """Write one account's MT940 file from the plist export and report its path."""
    if not account:
        print_error("The sta format holds one account with its balances: pass --account.")
        raise typer.Exit(1)
    wanted = account.replace(" ", "").casefold()
    accounts = export_accounts(inline_only=True)
    matches = [
        acc
        for acc in accounts
        if wanted
        in {
            value.replace(" ", "").casefold()
            for value in (acc.id, acc.iban, acc.account_number, acc.name)
            if value
        }
    ]
    if len(matches) != 1:
        found = "no account" if not matches else f"{len(matches)} accounts"
        print_error(f"'{account}' names {found}; pass an account ID, IBAN or unique name.")
        raise typer.Exit(1)
    target = matches[0]

    try:
        identification = account_identification(target)
        twins = [
            acc.name
            for acc in accounts
            if acc.id != target.id and _identification_or_none(acc) == identification
        ]
        if twins:
            raise Mt940Error(
                f"Account '{target.name}' and '{twins[0]}' share the account number the "
                "statement is identified by, so the file would not say which one it is."
            )

        # No end date: the balances are counted back from the account's current balance.
        exported = export_transactions(account_id=target.id, from_date=start, inline_only=True)
        transactions = [tx for tx in exported if tx.account_id == target.id]

        # The balance and the transactions are separate reads. A transaction MoneyMoney
        # books between them is in the list but not in the balance, which shifts every
        # balance. Both are read again: an unchanged balance and an unchanged list
        # leave no moment at which a booking can have come in between.
        after = [acc for acc in export_accounts(inline_only=True) if acc.id == target.id]
        again = export_transactions(account_id=target.id, from_date=start, inline_only=True)
        if (
            len(after) != 1
            or (after[0].balance, after[0].balance_reported)
            != (target.balance, target.balance_reported)
            or again != exported
        ):
            raise Mt940Error(
                f"The balance or the transactions of account '{target.name}' changed during "
                "the export, so the statement's balances would be wrong. Run the export again."
            )
        data = build_statement(target, transactions, last_day=end, include_pending=include_pending)
    except Mt940Error as e:
        print_error(str(e))
        raise typer.Exit(1) from e

    pending = sum(
        1 for tx in transactions if not tx.booked and (end is None or tx.booking_date <= end)
    )
    if pending and include_pending:
        print_warning(
            f"{pending} pending transaction(s) written; the balances from their day on "
            "are not the bank's."
        )
    elif pending:
        print_info(f"{pending} pending transaction(s) left out.")
    output_path = Path(output).expanduser() if output else None
    if not data:
        # An earlier statement left at the path would pass for this export's result.
        if output_path and output_path.is_file():
            output_path.unlink()
            print_warning(
                "No booked transactions in the range; no file written and the earlier "
                f"file at {output_path} removed."
            )
        else:
            print_warning("No booked transactions in the range; no file written.")
        return

    if output_path:
        output_path.write_bytes(data)
        print_success(f"Exported to: {output_path}")
    else:
        with tempfile.NamedTemporaryFile(prefix="MoneyMoney-", suffix=".sta", delete=False) as f:
            f.write(data)
        print(f.name)


def _identification_or_none(account: Account) -> str | None:
    try:
        return account_identification(account)
    except Mt940Error:
        return None


@app.command("export")
def export_file(
    account: Annotated[
        str | None,
        typer.Option(
            "--account",
            "-a",
            help="Filter by account ID, IBAN, or name (required for sta)",
        ),
    ] = None,
    from_date: Annotated[
        str | None,
        typer.Option("--from", "-f", help="Start date (YYYY-MM-DD)"),
    ] = None,
    to_date: Annotated[
        str | None,
        typer.Option("--to", "-t", help="End date (YYYY-MM-DD)"),
    ] = None,
    export_format: Annotated[
        str,
        typer.Option(
            "--format",
            help=f"Export format: {', '.join(sorted(EXPORT_FORMATS - {'plist'}))}",
        ),
    ] = "sta",
    output: Annotated[
        str | None,
        typer.Option("--output", "-o", help="Output file path (default: print temp file path)"),
    ] = None,
    include_pending: Annotated[
        bool,
        typer.Option(
            "--include-pending",
            help="sta: also write transactions the bank has not booked yet",
        ),
    ] = False,
) -> None:
    """Export transactions to a file (MT940, CSV, OFX, etc.).

    Exports transactions from MoneyMoney to various file formats.
    By default exports to MT940/STA format for import into accounting software.

    The MT940 file is written by mm itself for one account, in MoneyMoney's
    layout, and holds booked transactions only. The other formats are files
    MoneyMoney writes into its app container.

    Examples:
        mm export -a "DE89370400440532013000" --from 2024-01-01 --to 2024-12-31
        mm export -a "DE89370400440532013000" --format sta -o ~/transactions.sta
        mm export --format csv --from 2024-01-01
    """
    try:
        if export_format == "plist":
            print_error("Use 'mm transactions' command for plist/structured data.")
            raise typer.Exit(1)

        if export_format not in EXPORT_FORMATS:
            print_error(
                f"Unsupported format: {export_format}. "
                f"Supported: {', '.join(sorted(EXPORT_FORMATS - {'plist'}))}"
            )
            raise typer.Exit(1)

        # Parse dates
        start = parse_date(from_date) if from_date else None
        end = parse_date(to_date) if to_date else None

        if export_format == "sta":
            _export_statement(account, start, end, output, include_pending)
            return
        if include_pending:
            print_error("--include-pending applies to the sta format only.")
            raise typer.Exit(1)

        # Export transactions
        result = export_transactions(
            account_id=account,
            from_date=start,
            to_date=end,
            export_format=export_format,
        )

        # Result is a file path for non-plist formats
        if isinstance(result, str):
            temp_path = result

            if output:
                # Copy to specified output path
                import shutil
                from pathlib import Path

                output_path = Path(output).expanduser()
                try:
                    with Path(temp_path).open("rb"):
                        pass
                except PermissionError as e:
                    print_error(
                        f"Cannot read MoneyMoney's export file {temp_path}: macOS keeps "
                        "other programs out of MoneyMoney's app container. Allow the "
                        "calling app to access data from other apps, or use --format sta."
                    )
                    raise typer.Exit(1) from e
                shutil.copy(temp_path, output_path)
                print_success(f"Exported to: {output_path}")
            else:
                print(temp_path)

    except typer.Exit:
        raise
    except Exception as e:
        handle_applescript_error(e)


@app.command("set-category")
def set_category(
    transaction_id: Annotated[
        str,
        typer.Argument(help="Transaction ID (from transactions export)"),
    ],
    category: Annotated[
        str,
        typer.Argument(help="Category name or UUID"),
    ],
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Show what would be changed without applying"),
    ] = False,
) -> None:
    """Update the category of a transaction."""
    try:
        # Find category by name if not a UUID
        if len(category) < 32 or "-" not in category:
            cat = find_category_by_name(category)
            if not cat:
                print_error(f"Category not found: {category}")
                print_info("Use 'mm categories' to list available categories.")
                raise typer.Exit(1)
            category_id = cat.id
            category_name = cat.name
        else:
            category_id = category
            category_name = category

        if dry_run:
            print_info(f"Would set transaction {transaction_id} category to: {category_name}")
            print_info(f"Category ID: {category_id}")
            return

        # Apply the change
        set_transaction_category(transaction_id, category_id)
        print_success(f"Transaction {transaction_id} category set to: {category_name}")

    except Exception as e:
        handle_applescript_error(e)


@app.command("set-checkmark")
def set_checkmark(
    transaction_id: Annotated[
        str,
        typer.Argument(help="Transaction ID (from transactions export)"),
    ],
    state: Annotated[
        str,
        typer.Argument(help="Checkmark state: 'on' or 'off'"),
    ],
) -> None:
    """Set or clear the checkmark on a transaction.

    Useful for reconciliation marking workflows.

    Examples:
        mm set-checkmark 12345 on
        mm set-checkmark 12345 off
    """
    if state not in ("on", "off"):
        print_error(f"Invalid state: {state}. Use 'on' or 'off'.")
        raise typer.Exit(1)

    try:
        set_transaction_checkmark(transaction_id, checked=state == "on")
        print_success(f"Transaction {transaction_id} checkmark set to: {state}")
    except Exception as e:
        handle_applescript_error(e)


@app.command("set-comment")
def set_comment_cmd(
    transaction_id: Annotated[
        str,
        typer.Argument(help="Transaction ID (from transactions export)"),
    ],
    comment: Annotated[
        str,
        typer.Argument(help="Comment text (use empty string '' to clear)"),
    ],
) -> None:
    """Set a comment/note on a transaction.

    Useful for annotation workflows. Use an empty string to clear
    an existing comment.

    Examples:
        mm set-comment 12345 "Reviewed and approved"
        mm set-comment 12345 ""
    """
    try:
        set_transaction_comment(transaction_id, comment)
        if comment:
            print_success(f"Transaction {transaction_id} comment set to: {comment}")
        else:
            print_success(f"Transaction {transaction_id} comment cleared.")
    except Exception as e:
        handle_applescript_error(e)


@app.command()
def transfer(
    from_account: Annotated[
        str,
        typer.Option("--from-account", "-f", help="Source account name or IBAN"),
    ],
    to: Annotated[
        str,
        typer.Option("--to", "-t", help="Recipient name"),
    ],
    iban: Annotated[
        str,
        typer.Option("--iban", "-i", help="Recipient IBAN"),
    ],
    amount: Annotated[
        float,
        typer.Option("--amount", "-a", help="Amount to transfer (positive)"),
    ],
    purpose: Annotated[
        str,
        typer.Option("--purpose", "-p", help="Transfer purpose/reference"),
    ],
    outbox: Annotated[
        bool,
        typer.Option("--outbox", help="Queue in outbox instead of opening UI"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show what would be done without executing"),
    ] = False,
    confirm: Annotated[
        bool,
        typer.Option("--confirm", help="Skip interactive confirmation"),
    ] = False,
) -> None:
    """Create a SEPA bank transfer through MoneyMoney.

    Transfers money from a source account to a recipient. Requires
    confirmation by default for safety.

    Examples:
        mm transfer -f Girokonto -t "Max" -i DE89... -a 100 -p "R123"
        mm transfer -f Girokonto -t "Max" -i DE89... --dry-run
        mm transfer -f Girokonto -t "Max" -i DE89... --confirm --outbox
    """
    try:
        # Validate amount
        if amount <= 0:
            print_error("Amount must be positive.")
            raise typer.Exit(1)

        # Validate IBAN format
        try:
            normalized_iban = validate_iban(iban)
        except ValueError as e:
            print_error(str(e))
            raise typer.Exit(1) from e

        # Look up source account
        accs = export_accounts()
        from_account_lower = from_account.lower()
        matched = None
        for acc in accs:
            if (
                from_account_lower == acc.name.lower()
                or from_account_lower == acc.iban.lower()
                or from_account_lower == acc.account_number.lower()
            ):
                matched = acc
                break

        if not matched:
            print_error(f"Account not found: {from_account}")
            print_info("Use 'mm accounts' to list available accounts.")
            raise typer.Exit(1)

        # Determine the account identifier for AppleScript
        account_identifier = matched.iban or matched.account_number or matched.name

        # Show transfer summary
        console.print("\n[bold]Transfer Summary:[/bold]")
        console.print(f"  From:    {matched.name} ({account_identifier})")
        console.print(f"  To:      {to}")
        console.print(f"  IBAN:    {normalized_iban}")
        console.print(f"  Amount:  {amount:,.2f} EUR")
        console.print(f"  Purpose: {purpose}")
        if outbox:
            console.print("  Mode:    Queue in outbox")
        console.print()

        # Dry run: show summary and exit
        if dry_run:
            print_info("Dry run - no transfer executed.")
            return

        # Confirmation
        if not confirm:
            if not typer.confirm("Execute this transfer?"):
                print_warning("Transfer cancelled.")
                raise typer.Exit(0)

        # Execute transfer
        create_bank_transfer(
            account_number=account_identifier,
            recipient=to,
            iban=normalized_iban,
            amount=amount,
            purpose=purpose,
            outbox=outbox,
        )

        print_success(f"Transfer of {amount:,.2f} EUR to {to} initiated successfully.")

    except typer.Exit:
        raise
    except Exception as e:
        handle_applescript_error(e)


@app.command("suggest-rules")
def suggest_rules_cmd(
    from_date: Annotated[
        str | None,
        typer.Option("--from", "-f", help="Start date for uncategorized scan (YYYY-MM-DD)"),
    ] = None,
    to_date: Annotated[
        str | None,
        typer.Option("--to", "-t", help="End date for uncategorized scan (YYYY-MM-DD)"),
    ] = None,
    history_months: Annotated[
        int,
        typer.Option("--history", "-H", help="Months of history to analyze for patterns"),
    ] = 6,
    format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format"),
    ] = OutputFormat.TABLE,
) -> None:
    """Suggest MoneyMoney rules based on uncategorized transactions.

    Analyzes uncategorized transactions and compares against categorized
    ones to suggest auto-categorization rules. Also checks existing rules
    for coverage gaps.

    Defaults to the last 30 days if no date range is specified.

    Examples:
        mm suggest-rules
        mm suggest-rules --from 2026-01-01 --to 2026-01-31
        mm suggest-rules --history 12 --format json
    """
    try:
        # Parse dates - default to last 30 days if no range specified
        if from_date or to_date:
            start = parse_date(from_date) if from_date else None
            end = parse_date(to_date) if to_date else None
        else:
            # Default to last 30 days
            end = date.today()
            start = end - timedelta(days=30)

        # Get uncategorized transactions in the target range
        target_txs = export_transactions(from_date=start, to_date=end)
        uncategorized = [tx for tx in target_txs if not tx.category_name]

        if not uncategorized:
            print_warning("No uncategorized transactions found in the specified range.")
            return

        # Get historical categorized transactions for pattern matching
        # Go back history_months from the earliest uncategorized date
        earliest = min(tx.booking_date for tx in uncategorized)
        history_start = earliest - timedelta(days=history_months * 30)

        all_txs = export_transactions(from_date=history_start, to_date=end)
        categorized = [tx for tx in all_txs if tx.category_name]

        # Get categories with existing rules
        cats = export_categories()

        print_info(
            f"Analyzing {len(uncategorized)} uncategorized transactions "
            f"against {len(categorized)} categorized ones ({history_months}mo history)..."
        )

        # Run the analysis
        suggestions = suggest_rules(uncategorized, categorized, cats)

        if not suggestions:
            print_warning("No rule suggestions could be generated.")
            return

        output_suggestions(suggestions, format)

    except Exception as e:
        handle_applescript_error(e)


@app.command()
def portfolio(
    account: Annotated[
        str | None,
        typer.Option("--account", "-a", help="Filter by account name"),
    ] = None,
    format: Annotated[
        OutputFormat,
        typer.Option("--format", "-f", help="Output format"),
    ] = OutputFormat.TABLE,
) -> None:
    """View securities holdings and investment portfolio.

    Shows all securities across depot/investment accounts with
    current prices, market values, and gain/loss information.

    Examples:
        mm portfolio
        mm portfolio --account "Depot"
        mm portfolio --format json
    """
    try:
        portfolios = export_portfolio()

        # Filter by account name if provided
        if account:
            account_lower = account.lower()
            portfolios = [p for p in portfolios if account_lower in p.account_name.lower()]

        if not portfolios:
            print_warning("No portfolio data found.")
            return

        # Filter out empty portfolios (no securities)
        non_empty = [p for p in portfolios if p.securities]
        if not non_empty:
            print_warning("No securities found in portfolio accounts.")
            return

        output_portfolio(non_empty, format)

    except Exception as e:
        handle_applescript_error(e)


analyze_app = typer.Typer(
    name="analyze",
    help="Analyze financial data",
    context_settings={"help_option_names": ["-h", "--help"]},
)
app.add_typer(analyze_app)


@analyze_app.command("spending")
def analyze_spending(
    period: Annotated[
        str,
        typer.Option(
            "--period",
            "-p",
            help="Period: this-month, last-month, this-quarter, last-quarter, this-year",
        ),
    ] = "this-month",
    from_date: Annotated[
        str | None,
        typer.Option("--from", "-f", help="Override start date (YYYY-MM-DD)"),
    ] = None,
    to_date: Annotated[
        str | None,
        typer.Option("--to", "-t", help="Override end date (YYYY-MM-DD)"),
    ] = None,
    months: Annotated[
        int | None,
        typer.Option("--months", "-m", help="Restrict analysis to last N months"),
    ] = None,
    compare: Annotated[
        bool,
        typer.Option("--compare", "-c", help="Compare with previous period"),
    ] = False,
    account: Annotated[
        str | None,
        typer.Option("--account", "-a", help="Filter by account ID or IBAN"),
    ] = None,
    group: Annotated[
        list[str] | None,
        typer.Option("--group", "-g", help="Filter by account group (repeatable)"),
    ] = None,
    type_filter: Annotated[
        str | None,
        typer.Option("--type", help="Filter: income or expense"),
    ] = None,
    include_transfers: Annotated[
        bool,
        typer.Option(
            "--include-transfers",
            help="Include internal transfers",
        ),
    ] = False,
    transfers_only: Annotated[
        bool,
        typer.Option(
            "--transfers-only",
            help="Show only internal transfers",
        ),
    ] = False,
    format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format"),
    ] = OutputFormat.TABLE,
) -> None:
    """Analyze spending by category with optional budget comparison.

    Shows spending per category, optionally compared against budgets
    and/or the previous period. By default excludes internal transfers
    (configured via 'mm init') which would distort the analysis.

    Examples:
        mm analyze spending
        mm analyze spending --period last-month
        mm analyze spending --compare
        mm analyze spending --type expense --group Privat
        mm analyze spending --from 2026-01-01 --to 2026-01-31
    """
    if transfers_only and include_transfers:
        print_error("--transfers-only and --include-transfers are mutually exclusive.")
        raise typer.Exit(1)

    try:
        # Resolve date range
        if from_date or to_date:
            start = parse_date(from_date) if from_date else None
            end = parse_date(to_date) if to_date else None
            label = f"{start or '...'} to {end or '...'}"
        elif months is not None:
            today = date.today()
            start = (today.replace(day=1) - timedelta(days=(months - 1) * 30)).replace(day=1)
            end = today
            label = f"last {months} months"
        else:
            start, end, label = resolve_period(period)

        # Load accounts for group filtering and IBAN-based transfer detection
        all_accounts = None
        account_ids: set[str] | None = None
        if group or not include_transfers or transfers_only:
            all_accounts = export_accounts()
        if group and all_accounts:
            group_lower = [g.lower() for g in group]
            filtered_accs = [a for a in all_accounts if a.group.lower() in group_lower]
            account_ids = (
                {a.id for a in filtered_accs}
                | {a.iban for a in filtered_accs if a.iban}
                | {a.account_number for a in filtered_accs if a.account_number}
            )

        # Load transactions
        txs = export_transactions(
            account_id=account,
            from_date=start,
            to_date=end,
        )

        # Apply group filter
        if account_ids is not None:
            txs = [tx for tx in txs if tx.account_id in account_ids]

        # Apply type filter
        if type_filter:
            tf = type_filter.lower()
            if tf == "expense":
                txs = [tx for tx in txs if tx.amount < 0]
            elif tf == "income":
                txs = [tx for tx in txs if tx.amount > 0]

        # Load categories for budget info and transfer filtering
        cats = export_categories()

        # Filter transfers based on mode
        cfg = load_config()
        if transfers_only:
            transfer_ids = get_transfer_category_ids(cats, cfg.transfer_category)
            txs = extract_transfers(txs, transfer_ids, accounts=all_accounts)
        elif not include_transfers:
            transfer_ids = get_transfer_category_ids(cats, cfg.transfer_category)
            txs = filter_transfers(txs, transfer_ids, accounts=all_accounts, active_groups=group)

        if not txs:
            print_warning("No transactions found for the specified period.")
            return

        # Comparison period
        compare_txs = None
        compare_label = None
        if compare and start and end:
            prev_start, prev_end, compare_label = get_previous_period(start, end)
            compare_txs = export_transactions(
                account_id=account,
                from_date=prev_start,
                to_date=prev_end,
            )
            if account_ids is not None:
                compare_txs = [tx for tx in compare_txs if tx.account_id in account_ids]
            if transfers_only:
                compare_txs = extract_transfers(
                    compare_txs,
                    transfer_ids,
                    accounts=all_accounts,
                )
            elif not include_transfers:
                compare_txs = filter_transfers(
                    compare_txs,
                    transfer_ids,
                    accounts=all_accounts,
                    active_groups=group,
                )
            if type_filter:
                tf = type_filter.lower()
                if tf == "expense":
                    compare_txs = [tx for tx in compare_txs if tx.amount < 0]
                elif tf == "income":
                    compare_txs = [tx for tx in compare_txs if tx.amount > 0]

        # Run analysis
        results = compute_spending(txs, cats, compare_txs)

        if not results:
            print_warning("No spending data to analyze.")
            return

        output_spending(results, label, format, compare_label=compare_label)

    except ValueError as e:
        print_error(str(e))
        raise typer.Exit(1) from e
    except Exception as e:
        handle_applescript_error(e)


@analyze_app.command("cashflow")
def analyze_cashflow(
    months: Annotated[
        int,
        typer.Option("--months", "-m", help="Number of months to show"),
    ] = 6,
    period: Annotated[
        str,
        typer.Option("--period", "-p", help="Aggregation: monthly or quarterly"),
    ] = "monthly",
    group: Annotated[
        list[str] | None,
        typer.Option("--group", "-g", help="Filter by account group (repeatable)"),
    ] = None,
    include_transfers: Annotated[
        bool,
        typer.Option(
            "--include-transfers",
            help="Include internal transfers",
        ),
    ] = False,
    transfers_only: Annotated[
        bool,
        typer.Option(
            "--transfers-only",
            help="Show only internal transfers",
        ),
    ] = False,
    format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format"),
    ] = OutputFormat.TABLE,
) -> None:
    """Show monthly/quarterly income vs expenses over time.

    By default excludes internal transfers (configured via 'mm init')
    which would double-count money moved between own accounts.

    Examples:
        mm analyze cashflow
        mm analyze cashflow --months 12 --period quarterly
        mm analyze cashflow --group Privat
    """
    if transfers_only and include_transfers:
        print_error("--transfers-only and --include-transfers are mutually exclusive.")
        raise typer.Exit(1)

    try:
        # Load accounts for group filtering and IBAN-based transfer detection
        all_accounts = None
        account_ids: set[str] | None = None
        if group or not include_transfers or transfers_only:
            all_accounts = export_accounts()
        if group and all_accounts:
            group_lower = [g.lower() for g in group]
            filtered_accs = [a for a in all_accounts if a.group.lower() in group_lower]
            account_ids = (
                {a.id for a in filtered_accs}
                | {a.iban for a in filtered_accs if a.iban}
                | {a.account_number for a in filtered_accs if a.account_number}
            )

        # Load transactions for the lookback period
        from datetime import timedelta

        today = date.today()
        start = (today.replace(day=1) - timedelta(days=(months - 1) * 30)).replace(day=1)
        txs = export_transactions(from_date=start, to_date=today)

        if account_ids is not None:
            txs = [tx for tx in txs if tx.account_id in account_ids]

        # Filter transfers based on mode
        cfg = load_config()
        if transfers_only:
            cats = export_categories()
            transfer_ids = get_transfer_category_ids(cats, cfg.transfer_category)
            txs = extract_transfers(txs, transfer_ids, accounts=all_accounts)
        elif not include_transfers:
            cats = export_categories()
            transfer_ids = get_transfer_category_ids(cats, cfg.transfer_category)
            txs = filter_transfers(txs, transfer_ids, accounts=all_accounts, active_groups=group)

        if not txs:
            print_warning("No transactions found for the specified period.")
            return

        results = compute_cashflow(txs, months=months, granularity=period)

        if not results:
            print_warning("No cashflow data to analyze.")
            return

        output_cashflow(results, format)

    except Exception as e:
        handle_applescript_error(e)


@analyze_app.command("recurring")
def analyze_recurring(
    months: Annotated[
        int,
        typer.Option("--months", "-m", help="Lookback period in months"),
    ] = 12,
    min_occurrences: Annotated[
        int,
        typer.Option("--min-occurrences", "-n", help="Minimum occurrences to qualify"),
    ] = 3,
    group: Annotated[
        list[str] | None,
        typer.Option("--group", "-g", help="Filter by account group (repeatable)"),
    ] = None,
    include_transfers: Annotated[
        bool,
        typer.Option(
            "--include-transfers",
            help="Include internal transfers",
        ),
    ] = False,
    transfers_only: Annotated[
        bool,
        typer.Option(
            "--transfers-only",
            help="Show only internal transfers",
        ),
    ] = False,
    format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format"),
    ] = OutputFormat.TABLE,
) -> None:
    """Detect recurring transactions (subscriptions, standing orders).

    By default excludes internal transfers (configured via 'mm init')
    like credit card settlements which are not real subscriptions.

    Examples:
        mm analyze recurring
        mm analyze recurring --months 6 --min-occurrences 4
        mm analyze recurring --group Privat
    """
    if transfers_only and include_transfers:
        print_error("--transfers-only and --include-transfers are mutually exclusive.")
        raise typer.Exit(1)

    try:
        all_accounts = None
        account_ids: set[str] | None = None
        if group or not include_transfers or transfers_only:
            all_accounts = export_accounts()
        if group and all_accounts:
            group_lower = [g.lower() for g in group]
            filtered_accs = [a for a in all_accounts if a.group.lower() in group_lower]
            account_ids = (
                {a.id for a in filtered_accs}
                | {a.iban for a in filtered_accs if a.iban}
                | {a.account_number for a in filtered_accs if a.account_number}
            )

        from datetime import timedelta

        today = date.today()
        start = today - timedelta(days=months * 30)
        txs = export_transactions(from_date=start, to_date=today)

        if account_ids is not None:
            txs = [tx for tx in txs if tx.account_id in account_ids]

        # Filter transfers based on mode
        cfg = load_config()
        if transfers_only:
            cats = export_categories()
            transfer_ids = get_transfer_category_ids(cats, cfg.transfer_category)
            txs = extract_transfers(txs, transfer_ids, accounts=all_accounts)
        elif not include_transfers:
            cats = export_categories()
            transfer_ids = get_transfer_category_ids(cats, cfg.transfer_category)
            txs = filter_transfers(txs, transfer_ids, accounts=all_accounts, active_groups=group)

        if not txs:
            print_warning("No transactions found for the specified period.")
            return

        results = detect_recurring(txs, min_occurrences=min_occurrences)

        if not results:
            print_warning("No recurring transactions detected.")
            return

        output_recurring(results, format)

    except Exception as e:
        handle_applescript_error(e)


@analyze_app.command("merchants")
def analyze_merchants(
    period: Annotated[
        str,
        typer.Option(
            "--period",
            "-p",
            help="Period: this-month, last-month, this-quarter, last-quarter, this-year",
        ),
    ] = "this-month",
    from_date: Annotated[
        str | None,
        typer.Option("--from", "-f", help="Override start date (YYYY-MM-DD)"),
    ] = None,
    to_date: Annotated[
        str | None,
        typer.Option("--to", "-t", help="Override end date (YYYY-MM-DD)"),
    ] = None,
    type_filter: Annotated[
        str,
        typer.Option("--type", help="Filter: income, expense, or all"),
    ] = "expense",
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", help="Maximum merchants to show"),
    ] = 20,
    group: Annotated[
        list[str] | None,
        typer.Option("--group", "-g", help="Filter by account group (repeatable)"),
    ] = None,
    include_transfers: Annotated[
        bool,
        typer.Option(
            "--include-transfers",
            help="Include internal transfers",
        ),
    ] = False,
    transfers_only: Annotated[
        bool,
        typer.Option(
            "--transfers-only",
            help="Show only internal transfers",
        ),
    ] = False,
    format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format"),
    ] = OutputFormat.TABLE,
) -> None:
    """Top merchants by total spend.

    Defaults to expense transactions only. Use --type all to include
    both income and expenses, or --type income for income only.

    Examples:
        mm analyze merchants
        mm analyze merchants --period this-year --limit 30
        mm analyze merchants --type all
        mm analyze merchants --from 2026-01-01 --to 2026-01-31
    """
    if transfers_only and include_transfers:
        print_error("--transfers-only and --include-transfers are mutually exclusive.")
        raise typer.Exit(1)

    try:
        if from_date or to_date:
            start = parse_date(from_date) if from_date else None
            end = parse_date(to_date) if to_date else None
        else:
            start, end, _label = resolve_period(period)

        all_accounts = None
        account_ids: set[str] | None = None
        if group or not include_transfers or transfers_only:
            all_accounts = export_accounts()
        if group and all_accounts:
            group_lower = [g.lower() for g in group]
            filtered_accs = [a for a in all_accounts if a.group.lower() in group_lower]
            account_ids = (
                {a.id for a in filtered_accs}
                | {a.iban for a in filtered_accs if a.iban}
                | {a.account_number for a in filtered_accs if a.account_number}
            )

        txs = export_transactions(from_date=start, to_date=end)

        if account_ids is not None:
            txs = [tx for tx in txs if tx.account_id in account_ids]

        # Filter transfers based on mode
        cfg = load_config()
        if transfers_only:
            cats = export_categories()
            transfer_ids = get_transfer_category_ids(cats, cfg.transfer_category)
            txs = extract_transfers(txs, transfer_ids, accounts=all_accounts)
        elif not include_transfers:
            cats = export_categories()
            transfer_ids = get_transfer_category_ids(cats, cfg.transfer_category)
            txs = filter_transfers(txs, transfer_ids, accounts=all_accounts, active_groups=group)

        if not txs:
            print_warning("No transactions found for the specified period.")
            return

        # Pass None for "all" to show both income and expense
        effective_type = None if type_filter == "all" else type_filter
        results = compute_merchant_summary(
            txs,
            limit=limit,
            type_filter=effective_type,
        )

        if not results:
            print_warning("No merchant data to analyze.")
            return

        output_merchants(results, format)

    except ValueError as e:
        print_error(str(e))
        raise typer.Exit(1) from e
    except Exception as e:
        handle_applescript_error(e)


@analyze_app.command("top-customers")
def analyze_top_customers(
    period: Annotated[
        str,
        typer.Option(
            "--period",
            "-p",
            help="Period: this-month, last-month, this-quarter, last-quarter, this-year",
        ),
    ] = "this-month",
    from_date: Annotated[
        str | None,
        typer.Option("--from", "-f", help="Override start date (YYYY-MM-DD)"),
    ] = None,
    to_date: Annotated[
        str | None,
        typer.Option("--to", "-t", help="Override end date (YYYY-MM-DD)"),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", help="Maximum customers to show"),
    ] = 20,
    group: Annotated[
        list[str] | None,
        typer.Option("--group", "-g", help="Filter by account group (repeatable)"),
    ] = None,
    include_transfers: Annotated[
        bool,
        typer.Option(
            "--include-transfers",
            help="Include internal transfers",
        ),
    ] = False,
    transfers_only: Annotated[
        bool,
        typer.Option(
            "--transfers-only",
            help="Show only internal transfers",
        ),
    ] = False,
    format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format"),
    ] = OutputFormat.TABLE,
) -> None:
    """Income grouped by counterparty (customer).

    Excludes internal transfers by default so credit card settlements
    don't appear as "customers".

    Examples:
        mm analyze top-customers
        mm analyze top-customers --period this-year --limit 10
        mm analyze top-customers --group cognovis
    """
    if transfers_only and include_transfers:
        print_error("--transfers-only and --include-transfers are mutually exclusive.")
        raise typer.Exit(1)

    try:
        if from_date or to_date:
            start = parse_date(from_date) if from_date else None
            end = parse_date(to_date) if to_date else None
        else:
            start, end, _label = resolve_period(period)

        all_accounts = None
        account_ids: set[str] | None = None
        if group or not include_transfers or transfers_only:
            all_accounts = export_accounts()
        if group and all_accounts:
            group_lower = [g.lower() for g in group]
            filtered_accs = [a for a in all_accounts if a.group.lower() in group_lower]
            account_ids = (
                {a.id for a in filtered_accs}
                | {a.iban for a in filtered_accs if a.iban}
                | {a.account_number for a in filtered_accs if a.account_number}
            )

        txs = export_transactions(from_date=start, to_date=end)

        if account_ids is not None:
            txs = [tx for tx in txs if tx.account_id in account_ids]

        # Filter transfers based on mode
        cfg = load_config()
        if transfers_only:
            cats = export_categories()
            transfer_ids = get_transfer_category_ids(cats, cfg.transfer_category)
            txs = extract_transfers(txs, transfer_ids, accounts=all_accounts)
        elif not include_transfers:
            cats = export_categories()
            transfer_ids = get_transfer_category_ids(cats, cfg.transfer_category)
            txs = filter_transfers(txs, transfer_ids, accounts=all_accounts, active_groups=group)

        if not txs:
            print_warning("No transactions found for the specified period.")
            return

        results = compute_top_customers(txs, limit=limit)

        if not results:
            print_warning("No income transactions found.")
            return

        output_top_customers(results, format)

    except ValueError as e:
        print_error(str(e))
        raise typer.Exit(1) from e
    except Exception as e:
        handle_applescript_error(e)


@analyze_app.command("balance-history")
def analyze_balance_history(
    months: Annotated[
        int,
        typer.Option("--months", "-m", help="Number of months to show"),
    ] = 6,
    account: Annotated[
        str | None,
        typer.Option("--account", "-a", help="Filter by account name or IBAN"),
    ] = None,
    group: Annotated[
        list[str] | None,
        typer.Option("--group", "-g", help="Filter by account group (repeatable)"),
    ] = None,
    format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format"),
    ] = OutputFormat.TABLE,
) -> None:
    """Approximate historical balance per account.

    Works backwards from current balance using transaction history.

    Examples:
        mm analyze balance-history
        mm analyze balance-history --months 12 --account Girokonto
        mm analyze balance-history --group Hauptkonten
    """
    try:
        accs = export_accounts()

        # Filter accounts
        if account:
            account_lower = account.lower()
            accs = [
                a
                for a in accs
                if account_lower in a.name.lower() or account_lower == a.iban.lower()
            ]
        if group:
            group_lower = [g.lower() for g in group]
            accs = [a for a in accs if a.group.lower() in group_lower]

        if not accs:
            print_warning("No accounts found matching the criteria.")
            return

        # Load transactions for lookback period
        from datetime import timedelta

        today = date.today()
        start = (today.replace(day=1) - timedelta(days=months * 30)).replace(day=1)
        account_ids = (
            {a.id for a in accs}
            | {a.iban for a in accs if a.iban}
            | {a.account_number for a in accs if a.account_number}
        )
        txs = export_transactions(from_date=start, to_date=today)
        txs = [tx for tx in txs if tx.account_id in account_ids]

        results = compute_balance_history(accs, txs, months=months)

        if not results:
            print_warning("No balance history data.")
            return

        output_balance_history(results, format)

    except Exception as e:
        handle_applescript_error(e)


@app.command()
def init() -> None:
    """Set up mm-cli configuration interactively.

    Guides you through configuring:
    - Transfer category: which top-level category contains internal transfers
    - Excluded groups: which account groups to hide with --active flag

    Configuration is saved to ~/.config/mm-cli/config.toml
    """
    from mm_cli.config import CONFIG_FILE

    # Check for existing config
    existing = load_config()
    if CONFIG_FILE.exists():
        console.print("\n[bold]Current configuration:[/bold]")
        console.print(f"  Transfer category: {existing.transfer_category or '(none)'}")
        console.print(f"  Excluded groups:   {', '.join(existing.excluded_groups) or '(none)'}")
        console.print()
        if not typer.confirm("Overwrite existing configuration?"):
            print_info("Configuration unchanged.")
            raise typer.Exit(0)
        console.print()

    # --- Step 1: Transfer category ---
    console.print("[bold]Step 1: Transfer category[/bold]")
    console.print(
        "MoneyMoney may have a top-level category group for internal transfers\n"
        "(e.g. credit card settlements, transfers between own accounts).\n"
        "Transactions in this category are excluded from analysis by default.\n"
    )

    transfer_category = ""
    try:
        cats = export_categories()
        # Show top-level GROUP categories as options
        top_groups = [c for c in cats if c.indentation == 0 and c.group]
        if top_groups:
            console.print("Top-level category groups found in MoneyMoney:")
            for i, cat in enumerate(top_groups, 1):
                console.print(f"  {i}. {cat.name}")
            console.print("  0. Skip (no transfer category)")
            console.print()

            choice = typer.prompt(
                "Which group is your transfer category? Enter number",
                default="0",
            )
            try:
                idx = int(choice)
                if 1 <= idx <= len(top_groups):
                    transfer_category = top_groups[idx - 1].name
                    print_info(f"Selected: {transfer_category}")
                elif idx == 0:
                    print_info("Skipped transfer category.")
                else:
                    print_warning("Invalid choice, skipping.")
            except ValueError:
                print_warning("Invalid input, skipping.")
        else:
            print_warning("No top-level category groups found in MoneyMoney.")
    except Exception as e:
        print_warning(f"Could not fetch categories: {e}")
        console.print("You can enter the transfer category name manually.")
        manual = typer.prompt("Transfer category name (or empty to skip)", default="")
        transfer_category = manual.strip()

    console.print()

    # --- Step 2: Excluded groups ---
    console.print("[bold]Step 2: Excluded account groups[/bold]")
    console.print(
        "Some account groups may contain old/dissolved accounts you want to\n"
        "hide when using the --active flag.\n"
    )

    excluded_groups: list[str] = []
    try:
        accs = export_accounts()
        # Find unique group names
        all_groups = sorted({a.group for a in accs if a.group})
        if all_groups:
            console.print("Account groups found in MoneyMoney:")
            for i, grp in enumerate(all_groups, 1):
                console.print(f"  {i}. {grp}")
            console.print("  0. Skip (no excluded groups)")
            console.print()

            choice = typer.prompt(
                "Which groups to exclude with --active? Enter numbers separated by commas",
                default="0",
            )
            if choice.strip() != "0":
                for part in choice.split(","):
                    part = part.strip()
                    try:
                        idx = int(part)
                        if 1 <= idx <= len(all_groups):
                            excluded_groups.append(all_groups[idx - 1])
                    except ValueError:
                        pass
                if excluded_groups:
                    print_info(f"Excluded: {', '.join(excluded_groups)}")
                else:
                    print_info("No valid selections, skipping.")
            else:
                print_info("Skipped excluded groups.")
        else:
            print_warning("No account groups found in MoneyMoney.")
    except Exception as e:
        print_warning(f"Could not fetch accounts: {e}")
        console.print("You can enter group names manually (comma-separated).")
        manual = typer.prompt("Excluded groups (or empty to skip)", default="")
        if manual.strip():
            excluded_groups = [g.strip() for g in manual.split(",") if g.strip()]

    console.print()

    # --- Write config ---
    new_config = Config(
        transfer_category=transfer_category,
        excluded_groups=excluded_groups,
    )
    config_path = write_config(new_config)

    # --- Summary ---
    console.print("[bold]Configuration saved![/bold]")
    console.print(f"  File:              {config_path}")
    console.print(f"  Transfer category: {transfer_category or '(none)'}")
    console.print(f"  Excluded groups:   {', '.join(excluded_groups) or '(none)'}")
    console.print()
    print_success("Run 'mm accounts --active' or 'mm analyze spending' to use your config.")


@app.command()
def serve(
    install: Annotated[
        bool,
        typer.Option("--install", help="Install LaunchAgent for GUI-session auto-start"),
    ] = False,
    uninstall: Annotated[
        bool,
        typer.Option("--uninstall", help="Remove LaunchAgent and stop background server"),
    ] = False,
    host: Annotated[
        str | None,
        typer.Option("--host", help="LAN interface IP to bind (default: from config)"),
    ] = None,
    port: Annotated[
        int | None,
        typer.Option("--port", help="HTTP port (default: from config)"),
    ] = None,
    config_path: Annotated[
        Path | None,
        typer.Option("--config", help="Path to mm-cli config TOML"),
    ] = None,
    mask_sensitive: Annotated[
        bool | None,
        typer.Option("--mask-sensitive", help="Redact IBAN/account numbers in read tool output"),
    ] = None,
    transport: Annotated[
        str,
        typer.Option("--transport", help="MCP transport: streamable-http or stdio"),
    ] = "streamable-http",
) -> None:
    """Run the MoneyMoney MCP server over Streamable HTTP (or stdio)."""
    from mm_cli.serve import install_launch_agent, run_server, uninstall_launch_agent

    if install and uninstall:
        print_error("Use either --install or --uninstall, not both.")
        raise typer.Exit(1)

    if uninstall:
        uninstall_launch_agent()
        print_success("mm serve LaunchAgent removed.")
        return

    if install:
        path = install_launch_agent(config_path=config_path)
        print_success(f"mm serve LaunchAgent installed: {path}")
        return

    try:
        run_server(
            config_path=config_path,
            host=host,
            port=port,
            transport=transport,
            mask_sensitive=mask_sensitive,
        )
    except ValueError as exc:
        print_error(str(exc))
        raise typer.Exit(1) from exc
    except KeyboardInterrupt:
        print_info("mm serve stopped.")


if __name__ == "__main__":
    app()
