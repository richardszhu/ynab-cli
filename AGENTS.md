# Notes for agents

This CLI edits a real budget. YNAB's API has no undo, so a wrong bulk edit is permanent.

## What went wrong before

An agent ran `delete-unused-payees` on a real budget and deleted payees that were still in use.
Older transactions lost their payee, and the payees' rename rules were lost for good.

YNAB returns only **the last year** of transactions when `since_date` is left out, with no
sign that the list is incomplete. The agent then "verified" the result with another endpoint
that has the same default, and told the user the deletion was safe.

## YNAB API facts

- Always send `since_date` when listing transactions, including the per-account, per-category
  and per-payee endpoints. `YnabClient.get_transactions` does this
  (`ALL_HISTORY_SINCE`); use it instead of calling the endpoints directly.
- Transactions over 5 years old can be read but not edited. One of them in a bulk `PATCH`
  makes YNAB reject the request with a 400.
  The web app can still edit them.
- Memos on split transaction lines can't be edited.
- Deleting a payee blanks it on its transactions. Deleted payees' names can still be read with
  `GET payees?last_knowledge_of_server=1`, but not which transactions used them.
- Spec: https://api.ynab.com/papi/open_api_spec.yaml. Read an endpoint's defaults before
  relying on it.

## Before deleting or bulk-editing real data

1. Check the data is complete: the earliest transaction date should match the budget's start,
   not one year ago.
2. Save a JSON backup of the affected transactions and payees outside the repo, somewhere
   that isn't cleared like `/tmp`.
3. Verify in a way that could actually fail. A check that shares the code's assumptions
   proves nothing.
4. Show a dry run and get the user's explicit OK. Say what you haven't verified.
5. Change one item, compare every field with the backup, then do the rest and compare again.

Never commit tokens, budget data or backups.
