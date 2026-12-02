# FinGuard virtual demo

## Pre-flight (before the call)

- Use a local **demo/dev database** with `DEBUG=True`; start MySQL, Redis, Daphne on `:8000`, a Celery worker, and the Vite frontend on `:5173`.
- In a backend terminal, activate `../venv/bin/activate` before invoking management commands.
- In `fintech/`, start Daphne with `daphne -b 127.0.0.1 -p 8000 fintech.asgi:application`; start the worker with `celery -A fintech worker -l info`; in `frontend/`, start `npm run dev`.
- Run `../scripts/reset_demo.sh` from `fintech/` (or `./scripts/reset_demo.sh` from the repository root). Run it on the demo day so beneficiary ages and risk windows line up with the live run. It refuses unsafe DB settings and checks Redis, DB, Daphne, and Celery before flushing.
- Open two browser profiles side by side: customer at `http://localhost:5173/login`, analyst at `http://localhost:5173/login`. Sign in with `wanjiku@demo.finguard.test` and `analyst@demo.finguard.test`, password `Demo#1234` for both.
- Turn off desktop notifications and silence other app alerts. Keep a backup screen recording ready.
- The scammer is deliberately not saved in the seeded customer beneficiaries. For the live flow, add Quick Verify as a beneficiary immediately before Scenario 2: in the analyst profile open Django admin, go to **Wallets → Wallets**, locate the wallet for `scammer`, and copy its account number. In the customer profile use **Wallet → Beneficiaries → Add beneficiary**, paste that number, and save it as `Quick Verify`. This is a current UI requirement: transfers can only be sent to saved beneficiaries. Its age starts at this point.

## Three to four minute run-through

1. **Customer overview (25 seconds).** Sign in as Wanjiku. Point out the KSh **43,000.00** balance, then open **Payments → Transactions** and scroll through salary, rent, electricity tokens, Naivas groceries, airtime, and family transfers.
2. **Scenario 1 — ordinary transfer (30 seconds).** In **Transactions → Send money**, select **Mum**, enter **1500**, description **Family support**, and submit. Confirm the transfer dialog. The audience should see a completed transaction, score **0**, and balance **KSh 41,500.00**. Its margins are 30 points from review and 70 from block.
3. **Scenario 2 — hold (40 seconds).** Add Quick Verify as described above. Select it, enter **40000**, description **URGENT: verify your account**, and submit. Expected status `pending_review`, score **55**, flags **NEW_BENEFICIARY** and **DRAIN_WALLET**. The margins are 25 above the review cutoff and 15 below the block cutoff. The description is narrative only; it does not affect scoring. Show the pending status and current generic review banner. On the analyst profile open **Fraud monitoring**; when the new-case banner appears click **Refresh queue**, select the newest case, choose **Reject**, and enter **Recipient could not be verified**. Confirm. This returns the KSh 40,000 hold to Wanjiku; the notification feed receives a rejected event. Refresh **Transactions** to see the resolved status and restored balance.
4. **Scenario 3 — block (55 seconds).** Wanjiku's balance is now **KSh 41,500.00**. Make three quick transfers to **Mum**, each amount **10**, descriptions **Demo velocity check 1**, **Demo velocity check 2**, and **Demo velocity check 3**. All three complete. Together with Scenario 1 and the held/rejected attempt, they put five attempts inside the 10-minute velocity window. Then send **41000** to **Quick Verify**, description **URGENT: verify your account**. It leaves only KSh 470 if it were allowed, so `DRAIN_WALLET` joins **VELOCITY** and **NEW_BENEFICIARY**. Expected status `rejected`, score **95** (25 points above block cutoff); no funds move. The server computes and stores the exact score at request time.
5. **Audit record (30 seconds).** Copy the case reference from the analyst case dialog. From a terminal in `fintech/`, run `python ../manage.py show_demo_audit <CASE_REFERENCE>` and show the output. It lists append-only `risk.assessed`, `transfer.pending_review`, `case.opened`, and review decision rows for the hold. The existing review service currently records the reject action as `case.rejectd` (a spelling defect); the case and FraudReview status are correctly `rejected`.

The same sequence can be checked from `fintech/` with `python ../manage.py rehearse_demo --dry-run` (runs the services and rolls back) or `python ../manage.py rehearse_demo` (destructive; consumes the scenario). The rehearsed values above are stored in `apps/wallets/management/commands/rehearse_demo.py`.

The **KSh 43,000** seed balance is intentionally lower than the original KSh 85,000 target. With the required KSh 40,000 hold, it makes the new-payee transfer exceed the 90% drain threshold (score 55, with at least a 10-point margin from both cut-offs). After rejecting the hold, three KSh 10 transfers prime the 10-minute velocity rule; the final KSh 41,000 attempt combines velocity, new beneficiary, and drain for score 95. These scores depend on actual timestamps and history. Reset on the demo day before presenting.

No savings goal is seeded: the savings app has a movement service but no goal-creation service, and the seed must not insert service-owned data directly. The transaction history already supplies recurring-bill and weekly-spend patterns for the assistant.

## Customer experience: what is exposed

- **Hold response:** HTTP 202; `detail` is **“Your transfer is being reviewed and will complete shortly.”** `transaction.status` is `pending_review`; it appears in the sender's transaction history. The customer transaction serializer supplies only reference, type, direction, counterparty, amount, currency, status, description, and timestamp. The API does not explicitly say “paused”, explain why, or confirm the held money did not reach the recipient. While held, the service debits the sender ledger balance; approval credits the recipient, and rejection refunds the sender.
- **Block response:** HTTP 403; `detail` is **“We couldn't complete this transfer for security reasons. Contact support if you think this is a mistake.”** and code `transfer_blocked`. It does not include a reason or a report/contact action UI. The sender transaction list records the rejected attempt; there is no ledger movement.
- Neither response nor customer transaction serializer includes `fraud_score`, `fraud_flags`, rule names, assessment reasons, or the internal risk assessment. The event payloads for `transaction.under_review`, `transaction.blocked`, and `transaction.rejected` contain only reference/status (and the rejection event also has balance).
- The customer live feed receives a decision event and the notification page can replay events by cursor. The transaction list and balance do not themselves refresh from that event; refresh **Transactions** to show the resolved status/balance.

## If something goes wrong

- If records or balances are out of sequence, rerun `scripts/reset_demo.sh` only against the intended demo/dev DB. It flushes and rebuilds the dataset.
- If the real-time feed does not connect, verify Redis and Daphne, refresh both profiles, and use the backup screen recording. The REST notification replay can recover missed events, but the current analyst queue may need its **Refresh** button.
- If a scenario lands differently, stop and reset rather than retrying against partially consumed history. `python ../manage.py rehearse_demo --dry-run` checks the current data without persisting its transfer, beneficiary, and review writes or dispatching their outbox callbacks.
- Suggested narration: “This is a seeded development dataset. The backend makes the transfer decision and records it with the ledger and audit trail; the customer sees only a plain status, while authorized analysts can inspect the underlying assessment.”

## Frontend and API gap report

| Area | Severity | Current gap | Small suggested fix |
|---|---|---|---|
| Hold customer copy/reason | **Blocks demo** | The review banner is generic and has no plain-language reason or explicit reassurance that recipient funds have not arrived. | Add safe, generic copy for `pending_review` and explain that funds are held pending a decision. Keep rule names/score internal. |
| Block customer next action | **Polish** | The generic stop response says contact support, but the transfer form only renders an error string and offers no report/support action. No reason text is returned. | Add a support/report link and a generic safe explanation to the 403 state. |
| Customer live decision update | **Blocks demo** | Shell updates activity count from WebSocket events, but Transactions does not refresh its history/balance when a decision arrives. | On matching transaction event, reload wallet and first transaction page (or update that transaction in place). |
| Analyst new case live | **Blocks demo** | A new case triggers a banner and “Refresh queue”; the case does not appear in the list until that refresh. | Reload the case list when a `fraud.alert.created` event arrives, preserving current filters/page. |
| Analyst approve/reject/reason | **Working** | Case dialog supports both decisions and requires an investigation reason; API enforces a minimum five characters. | No change needed for this demo. |
| Analyst audit trail | **Polish** | AuditLog is read-only in Django admin but is absent from the analyst case detail API and dialog. | Add a permission-protected audit list to the case detail and display action, actor, time, and safe metadata. |
| Reject audit action label | **Polish** | `review_case` builds `case.{decision}d`; the rejected decision is persisted as `case.rejectd`. | Map each decision explicitly to `case.approved` or `case.rejected`. |
| REST cursor recovery | **Working with limit** | Customer `/api/v1/events/notifications/?after=…` and analyst `/api/v1/fraud/alerts/?after=…` return cursor-based batches. The hook runs catch-up after WebSocket connect, dedupes by ID, and Notifications can load older batches. | Add periodic catch-up or a visible retry if REST catch-up fails while the socket stays open; current catch-up errors are silently ignored. |
