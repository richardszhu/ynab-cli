import json
from fractions import Fraction
from typing import Any

import pytest
from click.testing import CliRunner

import ynab_cli
from ynab_cli import (
    add_flag,
    cli,
    flagged_amount,
    format_money,
    match_by_name,
    memo_has_flag,
    normalize_flag,
    parse_explicit_amount,
    parse_fraction,
    remove_flag,
    rename_flag,
)

## Money and memo parsing


@pytest.mark.parametrize(
    ("milliunits", "expected"),
    [(0, "$0.00"), (-12500, "-$12.50"), (1234567, "$1,234.57"), (-5, "-$0.01"), (-4, "$0.00")],
)
def test_format_money(milliunits: int, expected: str) -> None:
    assert format_money(milliunits) == expected


def test_normalize_flag() -> None:
    assert normalize_flag("trip") == "#trip"
    assert normalize_flag("#trip") == "#trip"
    with pytest.raises(Exception, match="empty"):
        normalize_flag("")


def test_parse_fraction() -> None:
    assert parse_fraction("half") == Fraction(1, 2)
    assert parse_fraction("HALF") == Fraction(1, 2)
    assert parse_fraction("2/3") == Fraction(2, 3)
    assert parse_fraction("1/0") is None
    assert parse_fraction("dinner") is None


def test_parse_explicit_amount() -> None:
    assert parse_explicit_amount("12.50") == 12500
    assert parse_explicit_amount("0.001") == 1
    assert parse_explicit_amount("nan") is None
    assert parse_explicit_amount("inf") is None
    assert parse_explicit_amount("dinner") is None


def test_memo_has_flag_is_case_insensitive() -> None:
    assert memo_has_flag("Dinner #Trip", "#trip")
    assert memo_has_flag("dinner #trip", "#Trip")
    assert not memo_has_flag("dinner #trips", "#trip")
    assert not memo_has_flag(None, "#trip")


@pytest.mark.parametrize(
    ("memo", "expected"),
    [
        ("dinner #trip", -50000),  # whole amount
        ("dinner #TRIP half", -25000),
        ("dinner #trip 1/4", -12500),
        ("dinner #trip 12.50", -12500),  # explicit amounts are outflows
    ],
)
def test_flagged_amount(memo: str, expected: int) -> None:
    assert flagged_amount(memo, "#trip", -50000) == expected


def test_flagged_amount_text_after_flag_counts_whole_amount() -> None:
    assert flagged_amount("#trip dinner with friends", "#trip", -50000) == -50000


@pytest.mark.parametrize("word", ["12.5o", "1/0", "$12", "1/2x"])
def test_flagged_amount_rejects_amount_typos(word: str) -> None:
    with pytest.raises(ValueError, match="looks like an amount"):
        flagged_amount(f"#trip {word}", "#trip", -50000)


@pytest.mark.parametrize(
    ("memo", "expected"),
    [
        ("dinner #trip", "dinner"),
        ("dinner #Trip 12.50", "dinner"),
        ("dinner #trip half", "dinner"),
        ("#trip dinner with friends", "dinner with friends"),  # keeps non-amount words
        ("#trip a #trip 3", "a"),
        ("no flag here", "no flag here"),
    ],
)
def test_remove_flag(memo: str, expected: str) -> None:
    assert remove_flag(memo, "#trip") == expected


def test_rename_flag() -> None:
    assert rename_flag("dinner #Trip half", "#trip", "#vacation") == "dinner #vacation half"


def test_add_flag() -> None:
    assert add_flag(None, "#trip") == "#trip"
    assert add_flag("", "#trip") == "#trip"
    assert add_flag("dinner", "#trip") == "dinner #trip"


def test_match_by_name() -> None:
    names = ["Chase Sapphire", "Chase Freedom", "Amex Gold"]
    assert match_by_name(names, "account", str, "amex") == "Amex Gold"
    assert match_by_name(names, "account", str, "chase freedom") == "Chase Freedom"
    with pytest.raises(ynab_cli.YnabError, match="more than one"):
        match_by_name(names, "account", str, "chase")
    with pytest.raises(ynab_cli.YnabError, match="No account matches"):
        match_by_name(names, "account", str, "citi")


## Commands, against a fake API


def txn(id: str, memo: str | None, amount: int = -50000, **extra: Any) -> dict[str, Any]:
    return {
        "id": id,
        "date": "2026-01-15",
        "account_id": "acct-1",
        "account_name": "Checking",
        "payee_name": f"Payee {id}",
        "payee_id": f"payee-{id}",
        "category_id": "cat-food",
        "category_name": "Food",
        "transfer_transaction_id": None,
        "amount": amount,
        "memo": memo,
        "deleted": False,
        "subtransactions": [],
        **extra,
    }


class FakeApi:
    def __init__(self, transactions: list[dict[str, Any]]) -> None:
        self.transactions = transactions
        self.scheduled: list[dict[str, Any]] = []
        self.payees: list[dict[str, Any]] = []
        self.deletes: list[str] = []
        self.rate_limit_after: int | None = None
        self.patches: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def __call__(
        self, method: str, path: str, *, params: Any = None, body: Any = None
    ) -> dict[str, Any]:
        self.calls.append((method, path, params))
        if method == "PATCH":
            self.patches.append(body)
            return {"transactions": body["transactions"]}
        if method == "DELETE":
            if self.rate_limit_after is not None and len(self.deletes) >= self.rate_limit_after:
                raise ynab_cli.RateLimitError("rate limited")
            self.deletes.append(path.rsplit("/", 1)[-1])
            return {}
        if path.endswith("scheduled_transactions"):
            return {"scheduled_transactions": self.scheduled}
        if path.endswith("payees"):
            return {"payees": self.payees}
        if path.endswith("transactions"):
            return {"transactions": self.transactions}
        if path.endswith("accounts"):
            return {"accounts": [{"id": "acct-1", "name": "Checking", "type": "checking"}]}
        if path.endswith("categories"):
            cats = [{"id": "cat-food", "name": "Food", "hidden": False}]
            return {"category_groups": [{"categories": cats}]}
        raise AssertionError(f"unexpected request {method} {path}")


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> FakeApi:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("YNAB_TOKEN", "test-token")
    monkeypatch.setattr(ynab_cli, "LEGACY_TOKEN_FILE", tmp_path / "none")
    monkeypatch.setattr(ynab_cli, "LEGACY_BUDGET_ID_FILE", tmp_path / "none")
    fake = FakeApi([])
    monkeypatch.setattr(ynab_cli.YnabClient, "request", fake)
    return fake


def run(*args: str, input: str | None = None) -> Any:
    result = CliRunner().invoke(cli, list(args), input=input)
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    return result


def test_total_json_includes_split_lines_and_skips_bad_amounts(api: FakeApi) -> None:
    split = txn("3", None, amount=-30000)
    split["subtransactions"] = [
        {"id": "3a", "amount": -10000, "memo": "#Trip", "deleted": False},
        {"id": "3b", "amount": -20000, "memo": "other", "deleted": False},
    ]
    api.transactions = [
        txn("1", "dinner #trip half"),
        txn("2", "#trip 12.5o"),
        split,
        txn("4", "#trip", deleted=True),
    ]
    result = run("total", "TRIP", "-o", "json")
    data = json.loads(result.stdout)
    assert [t["id"] for t in data["transactions"]] == ["1", "3a"]
    assert data["total"] == -35.0
    assert "not counted" in result.stderr


def test_unflag_dry_run_sends_nothing(api: FakeApi) -> None:
    api.transactions = [txn("1", "dinner #trip 12"), txn("2", "lunch")]
    result = run("unflag", "trip", "--dry-run")
    assert "+ dinner" in result.output
    assert "Dry run: 1" in result.output
    assert api.patches == []


def test_unflag_asks_before_sending(api: FakeApi) -> None:
    api.transactions = [txn("1", "#trip dinner")]
    run("unflag", "trip", input="n\n")
    assert api.patches == []
    run("unflag", "trip", input="y\n")
    assert api.patches == [{"transactions": [{"id": "1", "memo": "dinner"}]}]


def test_unflag_reports_split_lines_it_cannot_edit(api: FakeApi) -> None:
    split = txn("1", None)
    split["subtransactions"] = [{"id": "1a", "amount": -1, "memo": "#trip", "deleted": False}]
    api.transactions = [split]
    result = run("unflag", "trip", "--yes")
    assert "can't edit memos inside split" in result.stderr
    assert api.patches == []


def test_flag_category_skips_already_flagged(api: FakeApi) -> None:
    api.transactions = [txn("1", None), txn("2", "x #trip"), txn("3", "y", category_id="other")]
    run("flag-category", "trip", "--category", "food", "--yes")
    assert api.patches == [{"transactions": [{"id": "1", "memo": "#trip"}]}]


def test_spend_since_and_until(api: FakeApi) -> None:
    api.transactions = [
        txn("1", None, amount=-10000),
        txn("2", None, amount=-5000, date="2026-03-01"),
        txn("3", None, amount=-7000, transfer_transaction_id="t"),
    ]
    result = run(
        "spend", "-a", "check", "--since", "2026-01-01", "--until", "2026-02-01", "-o", "json"
    )
    assert json.loads(result.stdout)["total"] == 10.0
    assert (
        "GET",
        "plans/last-used/accounts/acct-1/transactions",
        {"since_date": "2026-01-01"},
    ) in api.calls


def test_menu_rejects_out_of_range_choice(api: FakeApi) -> None:
    api.transactions = []
    result = run("spend", input="5\n-1\n0\n")
    assert "Enter a number from 0 to 0" in result.stderr
    assert "TOTAL SPEND: $0.00" in result.stdout


def test_del_token_without_token(api: FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("YNAB_TOKEN")
    result = run("del-token")
    assert "No saved token" in result.output


def test_total_counts_flagged_split_once(api: FakeApi) -> None:
    split = txn("1", "#trip", amount=-100000)
    split["subtransactions"] = [
        {"id": "1a", "amount": -60000, "memo": "#trip", "deleted": False},
        {"id": "1b", "amount": -40000, "memo": "", "deleted": False},
    ]
    api.transactions = [split]
    data = json.loads(run("total", "trip", "-o", "json").stdout)
    assert data["total"] == -100.0
    assert [t["id"] for t in data["transactions"]] == ["1"]


def test_budget_by_exact_name_with_similar_names(api: FakeApi, monkeypatch: Any) -> None:
    budgets = [
        {"id": "b1", "name": "Personal 2023"},
        {"id": "b2", "name": "Personal"},
    ]
    monkeypatch.setattr(ynab_cli.YnabClient, "get_budgets", lambda self: budgets)
    result = run("budget", "personal")
    assert "Set budget to Personal (b2)" in result.stdout
    assert ynab_cli.load_saved_budget_id() == "b2"


def test_saved_token_is_owner_only(api: FakeApi) -> None:
    path = ynab_cli.save_token("secret\n")
    assert path.read_text() == "secret"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def payee(id: str, name: str, **extra: Any) -> dict[str, Any]:
    return {"id": id, "name": name, "transfer_account_id": None, "deleted": False, **extra}


@pytest.fixture
def payee_api(api: FakeApi) -> FakeApi:
    split = txn("2", None, payee_id=None)
    split["subtransactions"] = [{"id": "2a", "payee_id": "p-split", "deleted": False}]
    api.transactions = [txn("1", None, payee_id="p-used"), split]
    api.scheduled = [txn("s1", None, payee_id="p-scheduled")]
    api.payees = [
        payee("p-used", "Used"),
        payee("p-split", "Split"),
        payee("p-scheduled", "Scheduled"),
        payee("p-transfer", "Transfer : Savings", transfer_account_id="a"),
        payee("p-start", "Starting Balance"),
        payee("p-old1", "zzz Old"),
        payee("p-old2", "Aaa Old"),
    ]
    return api


def test_unused_payees_counts_scheduled_and_skips_built_in(payee_api: FakeApi) -> None:
    result = run("unused-payees")
    assert result.stdout.splitlines()[1:] == ["Aaa Old", "zzz Old"]


def test_delete_unused_payees_dry_run_and_confirm(payee_api: FakeApi) -> None:
    run("delete-unused-payees", "--dry-run")
    run("delete-unused-payees", input="n\n")
    assert payee_api.deletes == []
    result = run("delete-unused-payees", input="y\n")
    assert payee_api.deletes == ["p-old2", "p-old1"]
    assert "Deleted 2 payee(s)." in result.stdout


def test_delete_unused_payees_limit(payee_api: FakeApi) -> None:
    run("delete-unused-payees", "--limit", "1", "--yes")
    assert payee_api.deletes == ["p-old2"]


def test_delete_unused_payees_stops_at_rate_limit(payee_api: FakeApi) -> None:
    payee_api.rate_limit_after = 1
    result = run("delete-unused-payees", "--yes")
    assert result.exit_code == 1
    assert "Deleted 1 of 2 before hitting YNAB's rate limit" in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        ("total", "trip"),
        ("unflag", "trip"),
        ("rename-flag", "trip", "vacation"),
        ("flag-category", "trip", "--category", "food"),
        ("spend", "--account", "check"),
        ("window", "24"),
        ("unused-payees",),
        ("delete-unused-payees",),
    ],
)
def test_commands_fetch_full_history(api: FakeApi, args: tuple[str, ...]) -> None:
    # YNAB only returns the last year of transactions when since_date is left out.
    run(*args)
    fetches = [params for _, path, params in api.calls if path.endswith("/transactions")]
    assert fetches == [{"since_date": "1970-01-01"}]
