# IBKR adapter: interface contract only (LOCKED until Phase 11)

Status: documentation only. There is no IBKR code, dependency, credential,
secret name, host, port, or config flag in this repo, and none may be added
before the owner types "start Phase 11" (CLAUDE.md hard rule 1). This file says
what an implementation would have to satisfy, so the `BrokerAdapter` interface
does not need to change later.

## Unlock conditions (all required, from CLAUDE.md Phase 11)
- Strategy passed the Phase 4 gates AND 60-90 days of paper shadow with measured
  slippage within cost assumptions.
- Separate live keys under different secret names and a separate service account;
  paper and live never share credentials.
- Two independent switches: `KESTREL_MODE` (the existing setting; no new flag is
  added for IBKR) plus a Firestore flag set by hand. Either missing means paper.
- Hard limits in code (max capital, position size, daily loss, orders per day),
  kill switch tested before funding, every live order mirrored to an alert channel.

## Contract an implementation must meet
`kestrel_core.broker.BrokerAdapter` (only `get_account` today; position/order reads
and order methods arrive with the executor in Phase 8 and apply to every adapter):

| Method | Must return | Notes for IBKR |
|---|---|---|
| `get_account()` | `AccountSnapshot` (equity incl. unrealized P&L, cash, buying power, status, trading_blocked) | Map the account summary values; equity must include unrealized P&L (drawdown breaker uses it). |
| positions (Phase 8) | per symbol, signed integer qty | Contract ids must map to `Symbol`; anything unmappable raises `BrokerDataError`. |
| open orders (Phase 8) | incl. bracket children | `client_order_id` must round-trip (idempotency); orders without it are reconciliation mismatches. |

Behaviour every adapter must share with `AlpacaPaperAdapter`:
- Strict parsing; malformed or missing data raises `BrokerDataError` (fail safe).
- Errors carry status/type only, never credentials or request bodies.
- Constructor runs `assert_mode_consistent` and refuses any mode it does not support.
- Broker is source of truth; reconciliation every few minutes (Phase 8).
- Day-trading/margin rules come from broker config, not hardcoded.
- Session times from a calendar source, never hardcoded.

## Open questions for Phase 11 (not answered here)
- Which IBKR API surface (gateway vs web API) and how its session/auth model fits
  "agents never hold live keys" and Secret Manager.
- Whether server-side bracket/OCO semantics match the executor's assumptions.
- Paper-vs-live separation at IBKR (separate account ids and credentials).
