#!/usr/bin/env python3.13
"""YNAB CLI - Misc. automations for YNAB."""

import csv
import io
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any, TypeVar

import click
import requests
from dateutil.relativedelta import relativedelta

VERSION = "1.1.0"

BASE_API_URL = "https://api.ynab.com/v1/"
REQUEST_TIMEOUT_SECONDS = 30
MONEY_GRANULARITY = 1000
LAST_USED_BUDGET = "last-used"
# YNAB only returns the last year of transactions unless since_date is given.
ALL_HISTORY_SINCE = date(1970, 1, 1)
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

TOKEN_ENV_VAR = "YNAB_TOKEN"
TOKEN_FILENAME = "token"
BUDGET_ID_FILENAME = "budget_id"
# Older versions stored settings next to the script; they are still read as a fallback.
LEGACY_DIR = Path(__file__).resolve().parent
LEGACY_TOKEN_FILE = LEGACY_DIR / ".YNAB_PERSONAL_ACCESS_TOKEN"
LEGACY_BUDGET_ID_FILE = LEGACY_DIR / ".YNAB_BUDGET_ID"

FRACTION_WORDS: dict[str, Fraction] = {
    "full": Fraction(1),
    "all": Fraction(1),
    "half": Fraction(1, 2),
    "third": Fraction(1, 3),
    "fourth": Fraction(1, 4),
    "quarter": Fraction(1, 4),
    "fifth": Fraction(1, 5),
    "sixth": Fraction(1, 6),
    "seventh": Fraction(1, 7),
    "eighth": Fraction(1, 8),
}

OUTPUT_FORMATS = ["text", "json", "csv"]

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stderr,
)
logger = logging.getLogger("ynab-cli")

T = TypeVar("T")


class YnabError(click.ClickException):
    """An error shown to the user as `Error: <message>`, exiting with status 1."""


class RateLimitError(YnabError):
    """YNAB's limit of 200 requests per hour per token was reached."""


def warn(message: str) -> None:
    click.echo(f"Warning: {message}", err=True)


## CONFIG


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "ynab-cli"


def _read_setting(filename: str, legacy_file: Path) -> str | None:
    for path in (config_dir() / filename, legacy_file):
        if path.exists():
            value = path.read_text().strip()
            if value:
                return value
    return None


def _write_setting(filename: str, value: str) -> Path:
    directory = config_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / filename
    # Create the file owner-only from the start, so the token is never readable by others.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value)
    path.chmod(0o600)  # in case the file already existed with wider permissions
    return path


def load_token() -> str | None:
    return os.environ.get(TOKEN_ENV_VAR, "").strip() or _read_setting(
        TOKEN_FILENAME, LEGACY_TOKEN_FILE
    )


def save_token(token: str) -> Path:
    return _write_setting(TOKEN_FILENAME, token.strip())


def delete_saved_token() -> bool:
    deleted = False
    for path in (config_dir() / TOKEN_FILENAME, LEGACY_TOKEN_FILE):
        if path.exists():
            path.unlink()
            deleted = True
    return deleted


def load_saved_budget_id() -> str | None:
    return _read_setting(BUDGET_ID_FILENAME, LEGACY_BUDGET_ID_FILE)


def save_budget_id(budget_id: str) -> Path:
    return _write_setting(BUDGET_ID_FILENAME, budget_id)


## MONEY AND MEMO PARSING


def format_money(milliunits: int) -> str:
    """Format milliunits as dollars, e.g. -12500 -> '-$12.50'."""
    dollars = (Decimal(abs(milliunits)) / MONEY_GRANULARITY).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    sign = "-" if milliunits < 0 and dollars else ""
    return f"{sign}${dollars:,.2f}"


def to_dollars(milliunits: int) -> float:
    return float(Decimal(milliunits) / MONEY_GRANULARITY)


def normalize_flag(flag: str) -> str:
    """Add the # prefix to a flag if it is missing."""
    flag = flag.strip()
    if not flag or flag == "#":
        raise click.BadParameter("flag can't be empty")
    return flag if flag.startswith("#") else f"#{flag}"


def parse_fraction(word: str) -> Fraction | None:
    """Parse 'half', '1/3' etc. Returns None if the word isn't a fraction."""
    word = word.lower()
    if word in FRACTION_WORDS:
        return FRACTION_WORDS[word]
    match = re.fullmatch(r"(\d+)/(\d+)", word)
    if match and int(match[2]) != 0:
        return Fraction(int(match[1]), int(match[2]))
    return None


def parse_explicit_amount(word: str) -> int | None:
    """Parse a dollar amount such as '12.50' into milliunits. None if it isn't a number."""
    try:
        value = Decimal(word)
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    return int((value * MONEY_GRANULARITY).to_integral_value())


def is_amount_word(word: str) -> bool:
    return parse_explicit_amount(word) is not None or parse_fraction(word) is not None


def _flag_indexes(words: list[str], flag: str) -> list[int]:
    flag = flag.lower()
    return [i for i, word in enumerate(words) if word.lower() == flag]


def memo_has_flag(memo: str | None, flag: str) -> bool:
    return bool(_flag_indexes((memo or "").split(), flag))


def flagged_amount(memo: str | None, flag: str, amount: int) -> int:
    """Return the flagged amount in milliunits for a memo containing `flag`.

    `#flag` alone flags the whole transaction amount, `#flag half` or `#flag 1/3`
    flags a fraction of it, and `#flag 12.50` flags $12.50 of outflow. Ordinary text after
    the flag (`#flag dinner`) flags the whole amount. Raises ValueError if the word after
    the flag has digits but isn't an amount (e.g. `12.5o`), since that's likely a typo.
    """
    words = (memo or "").split()
    indexes = _flag_indexes(words, flag)
    if not indexes:
        raise ValueError(f"memo does not contain {flag}")
    i = indexes[0]
    if i + 1 >= len(words):
        return amount
    word = words[i + 1]
    explicit = parse_explicit_amount(word)
    if explicit is not None:
        return -explicit
    fraction = parse_fraction(word)
    if fraction is not None:
        return round(amount * fraction)
    if re.search(r"[\d/]", word):
        raise ValueError(f"'{word}' after {flag} looks like an amount but isn't one")
    return amount  # an ordinary word follows the flag, e.g. "#trip dinner"


def remove_flag(memo: str | None, flag: str) -> str:
    """Remove every occurrence of `flag` from a memo, with the amount after it if there is one."""
    words = (memo or "").split()
    result: list[str] = []
    skip_next = False
    for i, word in enumerate(words):
        if skip_next:
            skip_next = False
            continue
        if word.lower() == flag.lower():
            skip_next = i + 1 < len(words) and is_amount_word(words[i + 1])
            continue
        result.append(word)
    return " ".join(result)


def rename_flag(memo: str | None, old_flag: str, new_flag: str) -> str:
    words = (memo or "").split()
    return " ".join(new_flag if word.lower() == old_flag.lower() else word for word in words)


def add_flag(memo: str | None, flag: str) -> str:
    return f"{memo or ''} {flag}".strip()


## INTERACTIVE CHOICE


def match_by_name(items: list[T], kind: str, name_of: Callable[[T], str], query: str) -> T:
    """Pick the item named `query` (case-insensitive), else the only one whose name contains it."""
    q = query.strip().lower()
    exact = [item for item in items if name_of(item).lower() == q]
    if len(exact) == 1:
        return exact[0]
    partial = exact or [item for item in items if q in name_of(item).lower()]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        options = ", ".join(name_of(item) for item in items)
        raise YnabError(f"No {kind} matches '{query}'. Options: {options}")
    names = ", ".join(name_of(item) for item in partial)
    raise YnabError(f"'{query}' matches more than one {kind}: {names}")


def choose(items: list[T], kind: str, name_of: Callable[[T], str]) -> T:
    """Show a numbered menu on stderr and return the chosen item. Blank input cancels."""
    if not items:
        raise YnabError(f"No {kind}s found.")
    click.echo(f"{kind.upper()}S:", err=True)
    for i, item in enumerate(items):
        click.echo(f"{i}: {name_of(item)}", err=True)

    last = len(items) - 1
    while True:
        raw = click.prompt(
            f"Choose {'an' if kind[0] in 'aeiou' else 'a'} {kind} by number (blank to cancel)",
            default="",
            show_default=False,
            err=True,
        ).strip()
        if not raw:
            click.echo("Cancelled.", err=True)
            raise click.exceptions.Exit(0)
        if raw.isdigit() and 0 <= int(raw) <= last:
            return items[int(raw)]
        click.echo(f"Enter a number from 0 to {last}.", err=True)


def choose_or_match(items: list[T], kind: str, name_of: Callable[[T], str], query: str | None) -> T:
    if query:
        return match_by_name(items, kind, name_of, query)
    return choose(items, kind, name_of)


## API CLIENT


class YnabClient:
    def __init__(self, token: str, budget: str | None = None) -> None:
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"
        self._budget_arg = budget
        self._budget_id: str | None = None

    @classmethod
    def from_settings(cls, budget: str | None = None) -> "YnabClient":
        token = load_token()
        if not token:
            raise YnabError(
                "YNAB Personal Access Token not set.\n"
                "Get one at https://app.ynab.com/settings/developer, then run "
                f"`token <token>` or set the {TOKEN_ENV_VAR} environment variable."
            )
        return cls(token, budget)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = BASE_API_URL + path
        logger.debug(f"{method} {url} params={params}")
        if body:
            logger.debug(f"Request body: {json.dumps(body, indent=2)}")
        try:
            response = self.session.request(
                method, url, params=params, json=body, timeout=REQUEST_TIMEOUT_SECONDS
            )
        except requests.RequestException as e:
            raise YnabError(f"Could not reach YNAB: {e}") from e

        logger.debug(f"Response status: {response.status_code}")
        if response.status_code == 429:
            raise RateLimitError(
                "YNAB rate limit reached (200 requests per hour per token, over a rolling "
                "hour). Requests free up as earlier ones pass the one-hour mark."
            )
        if response.status_code == 401:
            raise YnabError("YNAB rejected the token. Set a new one with `token <token>`.")
        if not response.ok:
            try:
                detail = response.json()["error"]["detail"]
            except (ValueError, KeyError, TypeError):
                detail = response.text
            raise YnabError(f"YNAB API error {response.status_code}: {detail}")
        return response.json()["data"]

    # Budgets

    def get_budgets(self) -> list[dict[str, Any]]:
        return self.request("GET", "plans")["plans"]

    @property
    def budget_id(self) -> str:
        if self._budget_id is None:
            self._budget_id = self._resolve_budget_id()
        return self._budget_id

    def _resolve_budget_id(self) -> str:
        arg = self._budget_arg
        if arg:
            if arg == LAST_USED_BUDGET or UUID_RE.match(arg):
                return arg
            budget = match_by_name(self.get_budgets(), "budget", lambda b: b["name"], arg)
            return budget["id"]
        return load_saved_budget_id() or LAST_USED_BUDGET

    def budget_request(self, method: str, suffix: str, **kwargs: Any) -> dict[str, Any]:
        return self.request(method, f"plans/{self.budget_id}/{suffix}", **kwargs)

    # Budget data

    def get_accounts(self) -> list[dict[str, Any]]:
        accounts = self.budget_request("GET", "accounts")["accounts"]
        return [a for a in accounts if not a.get("deleted")]

    def get_transactions(
        self, since: date | None = None, account_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Transactions on or after `since`, or the full history if it's left out."""
        suffix = f"accounts/{account_id}/transactions" if account_id else "transactions"
        params = {"since_date": (since or ALL_HISTORY_SINCE).isoformat()}
        transactions = self.budget_request("GET", suffix, params=params)["transactions"]
        return [t for t in transactions if not t.get("deleted")]

    def get_category_groups(self) -> list[dict[str, Any]]:
        return self.budget_request("GET", "categories")["category_groups"]

    def get_payees(self) -> list[dict[str, Any]]:
        payees = self.budget_request("GET", "payees")["payees"]
        return [p for p in payees if not p.get("deleted")]

    def get_scheduled_transactions(self) -> list[dict[str, Any]]:
        scheduled = self.budget_request("GET", "scheduled_transactions")["scheduled_transactions"]
        return [t for t in scheduled if not t.get("deleted")]

    def delete_payee(self, payee_id: str) -> None:
        self.budget_request("DELETE", f"payees/{payee_id}")

    def update_memos(self, changes: list["MemoChange"]) -> int:
        body = {"transactions": [{"id": c.id, "memo": c.new_memo} for c in changes]}
        data = self.budget_request("PATCH", "transactions", body=body)
        return len(data.get("transactions", changes))


## TRANSACTION ROWS AND OUTPUT


@dataclass
class TxnRow:
    """One line of a transaction listing: a transaction, or one part of a split."""

    id: str
    date: str
    account: str
    payee: str
    amount: int
    memo: str
    flagged_amount: int | None = None
    parent_id: str | None = None


def live_subtransactions(t: dict[str, Any]) -> list[dict[str, Any]]:
    return [st for st in t.get("subtransactions") or [] if not st.get("deleted")]


def make_row(t: dict[str, Any], st: dict[str, Any] | None = None) -> TxnRow:
    if st is None:
        return TxnRow(
            id=t["id"],
            date=t["date"],
            account=t.get("account_name") or "",
            payee=t.get("payee_name") or "",
            amount=t["amount"],
            memo=t.get("memo") or "",
        )
    return TxnRow(
        id=st["id"],
        date=t["date"],
        account=t.get("account_name") or "",
        payee=st.get("payee_name") or t.get("payee_name") or "",
        amount=st["amount"],
        memo=st.get("memo") or "",
        parent_id=t["id"],
    )


def iter_memo_lines(
    transactions: list[dict[str, Any]],
) -> Iterator[tuple[dict[str, Any], dict[str, Any] | None]]:
    """Yield (transaction, None) for each transaction and (transaction, sub) for each split part."""
    for t in transactions:
        yield t, None
        for st in live_subtransactions(t):
            yield t, st


def _truncate(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def print_rows(
    rows: list[TxnRow], total: int, total_label: str, output: str, show_flagged: bool = False
) -> None:
    if output == "json":
        payload = {
            "transactions": [
                {
                    "id": r.id,
                    "parent_id": r.parent_id,
                    "date": r.date,
                    "account": r.account,
                    "payee": r.payee,
                    "amount": to_dollars(r.amount),
                    "memo": r.memo,
                    **(
                        {"flagged_amount": to_dollars(r.flagged_amount)}
                        if r.flagged_amount is not None
                        else {}
                    ),
                }
                for r in rows
            ],
            "total": to_dollars(total),
        }
        click.echo(json.dumps(payload, indent=2))
        return

    if output == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        header = ["id", "parent_id", "date", "account", "payee", "amount", "memo"]
        writer.writerow(header + (["flagged_amount"] if show_flagged else []))
        for r in rows:
            line = [r.id, r.parent_id or "", r.date, r.account, r.payee]
            line += [f"{to_dollars(r.amount):.2f}", r.memo]
            if show_flagged:
                flagged = "" if r.flagged_amount is None else f"{to_dollars(r.flagged_amount):.2f}"
                line.append(flagged)
            writer.writerow(line)
        click.echo(buffer.getvalue(), nl=False)
        return

    headers = ["DATE", "ACCOUNT", "PAYEE", "AMOUNT"] + (["FLAGGED"] if show_flagged else [])
    headers.append("MEMO")
    table = []
    for r in rows:
        payee = ("↳ " if r.parent_id else "") + r.payee
        cells = [r.date, _truncate(r.account, 24), _truncate(payee, 28), format_money(r.amount)]
        if show_flagged:
            cells.append(format_money(r.flagged_amount or 0))
        cells.append(r.memo.strip())
        table.append(cells)
    widths = [max(len(row[i]) for row in [headers, *table]) for i in range(len(headers) - 1)]
    money_columns = {3, 4} if show_flagged else {3}

    def render(cells: list[str]) -> str:
        parts = [
            cell.rjust(widths[i]) if i in money_columns else cell.ljust(widths[i])
            for i, cell in enumerate(cells[:-1])
        ]
        return "  ".join([*parts, cells[-1]]).rstrip()

    click.echo(render(headers))
    for cells in table:
        click.echo(render(cells))
    count = f"{len(rows)} transaction{'' if len(rows) == 1 else 's'}"
    click.echo(f"\n{total_label}: {format_money(total)} ({count})")


## MEMO EDITS


@dataclass
class MemoChange:
    id: str
    row: TxnRow
    old_memo: str
    new_memo: str


def plan_memo_changes(
    transactions: list[dict[str, Any]],
    new_memo_for: Callable[[dict[str, Any], dict[str, Any] | None], str | None],
) -> tuple[list[MemoChange], list[TxnRow]]:
    """Work out memo changes. Returns (changes, split parts that need a change but can't get one).

    YNAB's API can't update the subtransactions of an existing split, so split parts that
    would change are returned separately for the user to edit in the app.
    """
    changes: list[MemoChange] = []
    skipped: list[TxnRow] = []
    for t, st in iter_memo_lines(transactions):
        line = st or t
        new_memo = new_memo_for(t, st)
        old_memo = line.get("memo") or ""
        if new_memo is None or new_memo == old_memo:
            continue
        if st is not None:
            skipped.append(make_row(t, st))
        else:
            changes.append(MemoChange(t["id"], make_row(t), old_memo, new_memo))
    return changes, skipped


def apply_memo_changes(
    client: YnabClient,
    changes: list[MemoChange],
    skipped: list[TxnRow],
    dry_run: bool,
    yes: bool,
) -> None:
    for c in changes:
        r = c.row
        click.echo(f"{r.date}  {r.payee}  {format_money(r.amount)}")
        click.echo(f"  - {c.old_memo}")
        click.echo(f"  + {c.new_memo}")

    if skipped:
        warn(
            f"{len(skipped)} split line(s) also match, but YNAB's API can't edit memos inside "
            "split transactions. Change these in YNAB:"
        )
        for r in skipped:
            click.echo(f"  {r.date}  {r.payee}  {format_money(r.amount)}  {r.memo}", err=True)

    if not changes:
        click.echo("No transactions to change.")
        return
    if dry_run:
        click.echo(f"\nDry run: {len(changes)} transaction(s) would change. Nothing was sent.")
        return
    if not yes and not click.confirm(f"\nUpdate {len(changes)} transaction(s)?"):
        click.echo("Cancelled. Nothing was changed.")
        return
    updated = client.update_memos(changes)
    click.echo(f"Updated {updated} transaction(s).")


## COMMANDS: BUDGETS


def set_budget(budget_query: str | None, budget_override: str | None) -> None:
    client = YnabClient.from_settings(budget_override)
    budgets = client.get_budgets()
    saved = load_saved_budget_id()
    if saved and not budget_query:
        current = next((b["name"] for b in budgets if b["id"] == saved), saved)
        click.echo(f"Current budget: {current}", err=True)

    if budget_query:
        key = "id" if UUID_RE.match(budget_query) else "name"
        budget = match_by_name(budgets, "budget", lambda b: b[key], budget_query)
    else:
        budget = choose(budgets, "budget", lambda b: f"{b['name']} ({b['id']})")
    save_budget_id(budget["id"])
    click.echo(f"Set budget to {budget['name']} ({budget['id']})")


## COMMANDS: FLAGS


def total_with_flag(client: YnabClient, flag: str, since: date | None, output: str) -> None:
    flag = normalize_flag(flag)
    logger.info(f"Searching for transactions with flag: {flag}")
    transactions = client.get_transactions(since=since)
    logger.info(f"Found {len(transactions)} total transactions")

    rows: list[TxnRow] = []
    total = 0
    for t, st in iter_memo_lines(transactions):
        line = st or t
        if not memo_has_flag(line.get("memo"), flag):
            continue
        if st is not None and memo_has_flag(t.get("memo"), flag):
            continue  # the whole split is already counted through its parent's memo
        row = make_row(t, st)
        try:
            row.flagged_amount = flagged_amount(row.memo, flag, row.amount)
        except ValueError as e:
            warn(f"not counted: {row.date} {row.payee} ({row.memo!r}): {e}")
            continue
        rows.append(row)
        total += row.flagged_amount

    print_rows(rows, total, f"TOTAL {flag}", output, show_flagged=True)


def unflag_transactions(client: YnabClient, flag: str, dry_run: bool, yes: bool) -> None:
    flag = normalize_flag(flag)
    transactions = client.get_transactions()

    def new_memo(t: dict[str, Any], st: dict[str, Any] | None) -> str | None:
        memo = (st or t).get("memo")
        return remove_flag(memo, flag) if memo_has_flag(memo, flag) else None

    changes, skipped = plan_memo_changes(transactions, new_memo)
    apply_memo_changes(client, changes, skipped, dry_run, yes)


def rename_flag_transactions(
    client: YnabClient, old_flag: str, new_flag: str, dry_run: bool, yes: bool
) -> None:
    old_flag = normalize_flag(old_flag)
    new_flag = normalize_flag(new_flag)
    transactions = client.get_transactions()

    def new_memo(t: dict[str, Any], st: dict[str, Any] | None) -> str | None:
        memo = (st or t).get("memo")
        return rename_flag(memo, old_flag, new_flag) if memo_has_flag(memo, old_flag) else None

    changes, skipped = plan_memo_changes(transactions, new_memo)
    apply_memo_changes(client, changes, skipped, dry_run, yes)


def flag_category_transactions(
    client: YnabClient, flag: str, category_query: str | None, dry_run: bool, yes: bool
) -> None:
    flag = normalize_flag(flag)
    categories = [
        c
        for group in client.get_category_groups()
        for c in group["categories"]
        if not c["hidden"] and not c.get("deleted")
    ]
    category = choose_or_match(categories, "category", lambda c: c["name"], category_query)
    click.echo(f"Category: {category['name']}", err=True)
    transactions = client.get_transactions()

    def new_memo(t: dict[str, Any], st: dict[str, Any] | None) -> str | None:
        line = st or t
        if line.get("category_id") != category["id"] or memo_has_flag(line.get("memo"), flag):
            return None
        return add_flag(line.get("memo"), flag)

    changes, skipped = plan_memo_changes(transactions, new_memo)
    apply_memo_changes(client, changes, skipped, dry_run, yes)


## COMMANDS: SPEND AND CREDIT CARDS


def is_spend_transaction(transaction: dict[str, Any]) -> bool:
    is_transfer = transaction.get("transfer_transaction_id")
    is_statement_credit = transaction.get("category_name") == "Inflow: Ready to Assign"
    return not is_transfer and not is_statement_credit


def spend_for_account(
    client: YnabClient,
    account_query: str | None,
    since: date | None,
    until: date | None,
    output: str,
) -> None:
    accounts = client.get_accounts()
    account = choose_or_match(accounts, "account", lambda a: a["name"], account_query)
    click.echo(f"Account: {account['name']}", err=True)
    transactions = client.get_transactions(since=since, account_id=account["id"])

    rows: list[TxnRow] = []
    for t in transactions:
        if until and date.fromisoformat(t["date"]) > until:
            continue
        subs = live_subtransactions(t)
        if subs:
            rows += [make_row(t, st) for st in subs if is_spend_transaction(st)]
        elif is_spend_transaction(t):
            rows.append(make_row(t))

    total_spend = -sum(r.amount for r in rows)
    print_rows(rows, total_spend, "TOTAL SPEND", output)


def credit_card_openings_in_window(client: YnabClient, num_months: int) -> None:
    window_start = date.today() - relativedelta(months=num_months)
    cards = [a for a in client.get_accounts() if a["type"] == "creditCard"]
    # One request for every transaction instead of one per card, to stay under the rate limit.
    opening_dates: dict[str, date] = {}
    for t in client.get_transactions():
        if t.get("payee_name") == "Starting Balance":
            d = date.fromisoformat(t["date"])
            account_id = t["account_id"]
            opening_dates[account_id] = min(d, opening_dates.get(account_id, d))

    click.echo(f"ACCOUNTS OPENED IN THE LAST {num_months} MONTHS (since {window_start}):")
    total = 0
    for card in cards:
        opened = opening_dates.get(card["id"])
        if opened is None:
            warn(f"skipped {card['name']}: no 'Starting Balance' transaction")
            continue
        if opened >= window_start:
            total += 1
            closed = " [closed]" if card.get("closed") else ""
            click.echo(f"{card['name']} (Opened {opened}){closed}")
    click.echo(f"TOTAL: {total}")


## COMMANDS: PAYEES


# Payees YNAB creates itself and won't let you delete.
BUILT_IN_PAYEES = {
    "Starting Balance",
    "Manual Balance Adjustment",
    "Reconciliation Balance Adjustment",
}


def find_unused_payees(client: YnabClient) -> list[dict[str, Any]]:
    """Payees with no transactions or scheduled transactions (never transfer or built-in ones)."""
    used_payee_ids: set[str] = set()
    lines = [
        *iter_memo_lines(client.get_transactions()),
        *iter_memo_lines(client.get_scheduled_transactions()),
    ]
    for t, st in lines:
        if payee_id := (st or t).get("payee_id"):
            used_payee_ids.add(payee_id)

    return sorted(
        (
            p
            for p in client.get_payees()
            if p["id"] not in used_payee_ids
            and p["transfer_account_id"] is None
            and p["name"] not in BUILT_IN_PAYEES
        ),
        key=lambda p: p["name"].lower(),
    )


def unused_payees(client: YnabClient) -> None:
    click.echo("UNUSED PAYEES:")
    for p in find_unused_payees(client):
        click.echo(p["name"])


def delete_unused_payees(client: YnabClient, limit: int | None, dry_run: bool, yes: bool) -> None:
    payees = find_unused_payees(client)
    if not payees:
        click.echo("No unused payees.")
        return
    batch = payees[:limit] if limit else payees

    for p in batch:
        click.echo(p["name"])
    more = f" (the first {len(batch)} of {len(payees)})" if len(batch) < len(payees) else ""
    click.echo(f"\n{len(batch)} unused payee(s){more}.")
    click.echo("Deleting a payee can't be undone, and also deletes its rename rules and locations.")
    if dry_run:
        click.echo("Dry run: nothing was deleted.")
        return
    if not yes and not click.confirm(f"Delete {len(batch)} payee(s)?"):
        click.echo("Cancelled. Nothing was deleted.")
        return

    deleted = 0
    failed = 0
    for p in batch:
        try:
            client.delete_payee(p["id"])
        except RateLimitError:
            click.echo(
                f"Deleted {deleted} of {len(batch)} before hitting YNAB's rate limit "
                "(200 requests per hour per token, over a rolling hour). Run this again "
                "later to continue; capacity frees up gradually over the next hour."
            )
            raise click.exceptions.Exit(1) from None
        except YnabError as e:
            warn(f"couldn't delete {p['name']}: {e.message}")
            failed += 1
            continue
        deleted += 1
        click.echo(f"Deleted {p['name']}")
    click.echo(f"Deleted {deleted} payee(s)." + (f" {failed} failed." if failed else ""))


## CLI


@dataclass
class Settings:
    budget: str | None = None

    def client(self) -> YnabClient:
        return YnabClient.from_settings(self.budget)


pass_settings = click.make_pass_decorator(Settings)

date_option = click.DateTime(formats=["%Y-%m-%d"])
output_option = click.option(
    "--output",
    "-o",
    type=click.Choice(OUTPUT_FORMATS),
    default="text",
    show_default=True,
    help="Output format.",
)


def edit_options(f: Callable[..., Any]) -> Callable[..., Any]:
    f = click.option("--yes", "-y", is_flag=True, help="Don't ask for confirmation.")(f)
    f = click.option("--dry-run", is_flag=True, help="Show the changes without making them.")(f)
    return f


def as_date(value: Any) -> date | None:
    return value.date() if value else None


@click.group()
@click.version_option(version=VERSION)
@click.option("--debug", is_flag=True, help="Enable debug logging.")
@click.option("--verbose", "-v", is_flag=True, help="Enable verbose logging.")
@click.option(
    "--budget",
    "-b",
    metavar="NAME_OR_ID",
    help="Budget to use for this command. Defaults to the one set with `budget`, "
    "else your last-used budget.",
)
@click.pass_context
def cli(ctx: click.Context, debug: bool, verbose: bool, budget: str | None) -> None:
    """YNAB CLI - Misc. automations for YNAB"""
    if debug:
        logger.setLevel(logging.DEBUG)
        logging.getLogger("urllib3").setLevel(logging.DEBUG)
    elif verbose:
        logger.setLevel(logging.INFO)
    else:
        logger.setLevel(logging.WARNING)
    ctx.obj = Settings(budget=budget)


@cli.command()
@click.argument("token")
def token(token: str) -> None:
    """Set the YNAB personal access token needed to use the API."""
    path = save_token(token)
    click.echo(f"Saved token to {path}.")


@cli.command()
def del_token() -> None:
    """Delete the saved YNAB personal access token."""
    if delete_saved_token():
        click.echo("Deleted token.")
    else:
        click.echo("No saved token to delete.")
    if os.environ.get(TOKEN_ENV_VAR):
        warn(f"{TOKEN_ENV_VAR} is still set in your environment.")


@cli.command()
@click.argument("name", required=False)
@pass_settings
def budget(settings: Settings, name: str | None) -> None:
    """Set the budget to use. Pick from a list, or pass part of its NAME."""
    set_budget(name, settings.budget)


@cli.command()
@click.argument("flag")
@click.option("--since", type=date_option, help="Only transactions on or after this date.")
@output_option
@pass_settings
def total(settings: Settings, flag: str, since: Any, output: str) -> None:
    """Sum all transactions marked with #flag [amount].

    The amount can be a dollar figure (#trip 12.50), a fraction (#trip half, #trip 1/3),
    or left out to count the whole transaction. Memos on split lines are included.
    """
    total_with_flag(settings.client(), flag, as_date(since), output)


@cli.command()
@click.argument("flag")
@edit_options
@pass_settings
def unflag(settings: Settings, flag: str, dry_run: bool, yes: bool) -> None:
    """Remove #flag, and the amount after it, from every transaction."""
    unflag_transactions(settings.client(), flag, dry_run, yes)


@cli.command(name="rename-flag")
@click.argument("old_flag")
@click.argument("new_flag")
@edit_options
@pass_settings
def rename_flag_cmd(
    settings: Settings, old_flag: str, new_flag: str, dry_run: bool, yes: bool
) -> None:
    """Rename OLD_FLAG to NEW_FLAG in every transaction."""
    rename_flag_transactions(settings.client(), old_flag, new_flag, dry_run, yes)


@cli.command()
@click.argument("flag")
@click.option("--category", "-c", help="Category name (or part of it). Prompts if left out.")
@edit_options
@pass_settings
def flag_category(
    settings: Settings, flag: str, category: str | None, dry_run: bool, yes: bool
) -> None:
    """Add FLAG to every transaction in a category that doesn't already have it."""
    flag_category_transactions(settings.client(), flag, category, dry_run, yes)


@cli.command()
@click.option("--account", "-a", help="Account name (or part of it). Prompts if left out.")
@click.option("--since", type=date_option, help="Only spend on or after this date.")
@click.option("--until", type=date_option, help="Only spend on or before this date.")
@output_option
@pass_settings
def spend(settings: Settings, account: str | None, since: Any, until: Any, output: str) -> None:
    """Find the total spend for an account (to see progress towards a MSR).

    Transfers and statement credits are left out. Use --since with the card's opening
    date to count only spend inside the minimum-spend window.
    """
    spend_for_account(settings.client(), account, as_date(since), as_date(until), output)


@cli.command()
@click.argument("num_months", type=click.IntRange(min=1))
@pass_settings
def window(settings: Settings, num_months: int) -> None:
    """Count the credit cards opened in the last NUM_MONTHS."""
    credit_card_openings_in_window(settings.client(), num_months)


@cli.command(name="unused-payees")
@pass_settings
def unused_payees_cmd(settings: Settings) -> None:
    """List payees with no transactions or scheduled transactions."""
    unused_payees(settings.client())


@cli.command(name="delete-unused-payees")
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    help="Delete at most this many (YNAB allows 200 requests per hour).",
)
@edit_options
@pass_settings
def delete_unused_payees_cmd(
    settings: Settings, limit: int | None, dry_run: bool, yes: bool
) -> None:
    """Delete payees with no transactions or scheduled transactions.

    Transfer payees and YNAB's built-in payees are never deleted. YNAB allows 200
    requests per hour, so a long list may take several runs; each run picks up where
    the last one stopped.
    """
    delete_unused_payees(settings.client(), limit, dry_run, yes)


if __name__ == "__main__":
    cli()
