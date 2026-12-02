# FinGuard virtual demo

## Demo-day pre-flight checklist

- [ ] Start MySQL using a dedicated demo/dev database, Redis, Daphne at `127.0.0.1:8000`, Celery (`celery -A fintech worker -l info`), and Vite (`cd frontend && npm run dev`). Set `DEBUG=True`; configure DB credentials and optional `SUPPORT_EMAIL` / `SUPPORT_PHONE` in the local environment. Do not use a production database.
- [ ] Activate the backend environment (`source venv/bin/activate`) and run `./scripts/reset_demo.sh` from the repository root. Expected checks: safe demo DB, Django DB check, Redis reachable, Daphne reachable, Celery worker reachable, then migrations and demo seed credentials. The reset script requires `DEBUG=True` and a database name containing `demo` or `dev`; it checks DB, Redis, Daphne and Celery before flushing.
- [ ] From `fintech/`, run `python ../manage.py rehearse_demo --dry-run`. Expected outcomes: COMPLETE **0**, HOLD **55**, BLOCK **95**, followed by rollback confirmation. This checks the current data without keeping transfers or firing post-commit outbox delivery. The ordinary command consumes the data.
- [ ] Open separate browser profiles at `http://localhost:5173/login`: customer `wanjiku@demo.finguard.test` and analyst `analyst@demo.finguard.test`; both use `Demo#1234`. Have customer Transactions and analyst Fraud monitoring ready.
- [ ] If WebSocket updates fail, check Redis/Daphne, refresh both profiles, use Notifications REST replay, and manually refresh Transactions and the analyst queue. If Celery is down, outbox delivery attempts inline WebSocket push; if that also fails, REST refresh is the fallback. Keep the backup screen recording ready.

## Three to four minute run-through

Reset the dataset on the demo day. Scores depend on the date, seeded transaction timestamps, rolling history and the current risk windows.

1. **Overview — about 20 seconds.** Sign in as Wanjiku. Point out the seeded **KSh 43,000.00** balance, then open **Transactions** and identify salary, rent, electricity tokens, groceries, airtime and family payments.
2. **COMPLETE — about 25 seconds.** In **Transactions → Send money**, select **Mum**, enter amount **1500**, description **Family support**, then submit and confirm. Expected: **Completed**, score **0**, balance **KSh 41,500.00**. Margin: 30 below review cutoff 30 and 70 below block cutoff 70.
3. **HOLD — about 45–55 seconds.** In analyst admin, locate the `scammer` wallet and copy its account number. In the customer profile, add it under **Wallet → Beneficiaries** as **Quick Verify**. This beneficiary is deliberately not seeded so its age is under 24 hours at send time. Select it, enter **40000**, description **URGENT: verify your account**, and confirm. Expected: **Pending review**, score **55**; margin 25 above review cutoff and 15 below block cutoff. The customer sees “We paused this transfer to protect you”, “This recipient is new to you.” and “KSh 40,000.00 is set aside from your available balance. The recipient has not received it.” Show the held amount and Pending review. In analyst Fraud monitoring, open the newest case, choose **Reject**, enter **Recipient could not be verified**, and confirm. The customer sees that the held amount was returned and nothing was sent; balance and history update live.
4. **BLOCK — about 55–70 seconds (longer than the 45-second target).** After rejecting the hold, balance is **KSh 41,500.00**. Send three transfers to **Mum**, each amount **10**, descriptions **Demo velocity check 1**, **Demo velocity check 2**, and **Demo velocity check 3**. Then send **41000** to **Quick Verify**, description **URGENT: verify your account**. Expected: stopped/rejected, score **95**, margin 25 above block cutoff and 65 above review cutoff; no money moves. The explanation is “This recipient is new to you.” and “No money moved from your wallet.” The primary **Secure my wallet** action requires confirmation and uses the existing freeze endpoint; **Wallet → Unfreeze wallet** is the recovery path. **Contact support** opens configured email or phone and does not claim to create a ticket. This step exceeds 45 seconds because of the three velocity priming transfers plus the blocked attempt. To shorten the live part, do two KSh 10 priming transfers during setup immediately before the run, confirm they are still inside the 10-minute velocity window, then do one KSh 10 transfer and the KSh 41,000 attempt live.
5. **Close — about 15 seconds.** Show the resulting transaction history and notification resolution. Total expected time is about **3–4 minutes** when the transitions are rehearsed.

For safe rehearsal without consuming the seed, run `python ../manage.py rehearse_demo --dry-run` from `fintech/`. To inspect the hold audit rows, run `python ../manage.py show_demo_audit <CASE_REFERENCE>`.

## Customer-visible reason mapping

One safe sentence is selected from the applicable rule categories. Internal scores, flags, rule names and codes remain internal.

| Internal trigger | Customer-facing category sentence |
|---|---|
| Single-transfer limit | This transfer is over the single-transfer limit. |
| Daily transfer limit | This transfer would exceed your daily transfer limit. |
| New beneficiary | This recipient is new to you. |
| Amount anomaly | This amount is unusual for your recent activity. |
| Wallet drain | This transfer would use most of your available balance. |
| Velocity | There have been several transfer attempts in a short time. |
| Recent rejections | Several recent transfer attempts could not be completed. |
| Odd hour | This transfer is being made at an unusual time. |
| New wallet | This account is new. |
| Mule fan-in | The recipient account has unusual incoming activity. |

## Final customer wording

- **Hold (HTTP 202):** Title **“We paused this transfer to protect you”**; a mapped reason sentence; **“KSh {amount} is set aside from your available balance. The recipient has not received it.”**; status **Pending review** and the held amount. The recipient has not received the funds.
- **Block (HTTP 403):** Title **“This transfer was stopped”**; a mapped reason sentence; **“No money moved from your wallet.”**; primary **Secure my wallet** with a confirmation step, plus secondary **Contact support**. Support links use `SUPPORT_EMAIL` and optional `SUPPORT_PHONE`; a development-only placeholder email is supplied. Contact opens an email/phone app and does not create a ticket.
- **Approved resolution:** **“Transfer approved”** and **“Your transfer passed review and was sent to the recipient.”**
- **Rejected resolution:** **“Transfer rejected after review”** and **“The held amount has been returned to your available balance. Nothing was sent to the recipient.”**
- Customer events contain safe resolution copy. On a live event, the frontend refreshes transaction history and wallet balance without reloading the page. If the socket is unavailable, the customer can recover through REST notification history and a manual refresh.

## Seed and engine notes

- Wanjiku's final seed balance is **KSh 43,000**, changed from KSh 85,000 so the KSh 40,000 new-recipient hold scores **55** with at least 10 points' margin from both cutoffs. Rejecting the hold restores the balance. The KSh 41,000 final attempt then leaves only KSh 500 available if allowed and combines velocity, new recipient and drain risk for score **95**.
- The scammer is not a seeded beneficiary. Add **Quick Verify** at the start of Scenario 2 so the beneficiary is new during the send.
- Transfer descriptions are narrative only; the engine ignores them.
- The demo-day reset is mandatory because scores and ages depend on dates and rolling windows.
- The repo contains `apps/` and `fintech/apps/` copies. Both remain in sync for the demo command and backend implementation; neither is deleted by this change.
