# ynab-cli
Misc. automations for YNAB

YNAB API: https://api.ynab.com/v1

## Installation
```bash
pip3 install -r requirements.txt
```

## Setup (Make Executable)
```bash
chmod +x ynab_cli.py
```

## Usage
```bash
# Direct execution
./ynab_cli.py --help
./ynab_cli.py spend

# Or with python
python3.13 ynab_cli.py --help
```

### Logging Options
```bash
./ynab_cli.py budget              # Normal (errors only)
./ynab_cli.py --verbose budget    # + info messages
./ynab_cli.py --debug budget      # + API details
```

### Choosing a budget per command
```bash
./ynab_cli.py --budget "Personal" total trip
```
`--budget` takes a budget name (or part of it) or ID. Without it, commands use the budget set with `budget`, or your last-used budget in YNAB if none is set.

## Commands

### Authentication
```bash
./ynab_cli.py token <personal_access_token>
```
Saves the YNAB personal access token to `~/.config/ynab-cli/token` (or `$XDG_CONFIG_HOME/ynab-cli/token`). You can also set the `YNAB_TOKEN` environment variable instead, which takes priority. Tokens saved next to the script by older versions are still read.

```bash
./ynab_cli.py del-token
```
Deletes the saved token.

### Budget Management
```bash
./ynab_cli.py budget [name]
```
Sets the budget to perform actions on. Pick from a list, or pass part of the budget's name.

### Flags
Flags are words like `#trip` in a transaction memo, optionally followed by an amount:
- `#trip` counts the whole transaction
- `#trip half` or `#trip 1/3` counts a fraction of it (`full`, `half`, `third`, `quarter`, ... `eighth` also work)
- `#trip 12.50` counts $12.50 of outflow

Flags are matched case-insensitively, and memos on split transaction lines are included. If a split transaction's own memo has the flag, the whole transaction is counted once and its lines are not counted again.

```bash
./ynab_cli.py total <flag> [--since YYYY-MM-DD] [-o text|json|csv]
```
Lists every transaction with the flag and sums the flagged amounts. Text after a flag is fine (`#trip dinner` counts the whole amount), but a word with digits that isn't a valid amount (e.g. `#trip 12.5o`) is reported as a likely typo and left out of the total.

```bash
./ynab_cli.py unflag <flag> [--dry-run] [--yes]
./ynab_cli.py rename-flag <old_flag> <new_flag> [--dry-run] [--yes]
./ynab_cli.py flag-category <flag> [--category NAME] [--dry-run] [--yes]
```
- `unflag` removes the flag, and the amount after it if there is one, from every transaction.
- `rename-flag` renames a flag in every transaction.
- `flag-category` adds the flag to every transaction in a category that doesn't already have it.

These commands show each memo change and ask before saving. `--dry-run` only shows the changes; `--yes` skips the question. YNAB's API can't edit memos inside split transactions, so matching split lines are listed for you to change in the YNAB app.

### Credit Card Analysis
```bash
./ynab_cli.py spend [--account NAME] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [-o text|json|csv]
```
Finds the total spend for an account, to track progress towards a minimum spend requirement. Transfers and statement credits are left out. Use `--since` with the card's opening date to count only spend inside the window. Without `--account`, you pick from a list.

```bash
./ynab_cli.py window <num_months>
```
Finds the number of new credit cards opened in the last num_months. Based on the 'Starting Balance' payee, and on accounts in YNAB (be wary of AU cards).

### Data Management
```bash
./ynab_cli.py unused-payees
```
Lists payees with no transactions or scheduled transactions. Transfer payees and YNAB's built-in payees (Starting Balance, balance adjustments) are left out.

```bash
./ynab_cli.py delete-unused-payees [--limit N] [--dry-run] [--yes]
```
Deletes those payees, after listing them and asking. Deleting a payee can't be undone and also deletes its rename rules and locations. YNAB allows 200 requests per hour, so a long list may take several runs; each run picks up where the last one stopped.

### Rate limits
YNAB allows **200 API requests per hour per access token**, counted over a rolling hour: once you hit the limit, capacity comes back gradually as your earlier requests become more than an hour old. Everything using the same token shares the limit, including other scripts and MCP connections. When the limit is reached, commands stop with `Error: YNAB rate limit reached`.

Requests each command makes:

| Command | Requests |
|---|---|
| `token`, `del-token` | 0 |
| `total`, `budget` | 1 |
| `spend`, `window` | 2 |
| `unflag`, `rename-flag` | 1, plus 1 to save the changes |
| `flag-category` | 2, plus 1 to save the changes |
| `unused-payees` | 3 |
| `delete-unused-payees` | 3, plus **1 per payee deleted** |

`--budget NAME` adds 1 request to any command (not when given an ID). Bulk edits save every change in a single request, however many transactions they touch.

Only `delete-unused-payees` makes requests one after another, so it is the only command likely to hit the limit: a run deletes at most about 195 payees. When it stops at the limit it says how many it deleted; run it again later and it continues where it left off. Use `--limit N` to leave requests free for other commands.

### Debugging
Use the `--debug` flag with any command to enable detailed logging:
```bash
./ynab_cli.py --debug budget
```

## Requirements
- Python 3.10+
- click
- requests
- python-dateutil

See requirements.txt

## Development

### Code Formatting

This project uses [ruff](https://docs.astral.sh/ruff/) for code formatting and linting.

**Quick start:**
```bash
# Install development dependencies
pip3 install -r requirements-dev.txt

# Format and fix all code issues
ruff format . && ruff check --fix .
```

**Other useful commands:**
```bash
# Format only
ruff format .

# Run the tests
python3 -m pytest

# Check for issues without fixing
ruff check .

# Format a specific file
ruff format ynab_cli.py
```
