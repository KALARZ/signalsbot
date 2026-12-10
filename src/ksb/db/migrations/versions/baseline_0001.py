"""Baseline: the schema of the tables as Phases 1-4 created them with ``create_all``.

The statements are SQLAlchemy's own DDL for each database, generated from the models
when the migrations were introduced (Phase 5) and frozen here: a migration must not
change when the models do. tests/db/test_migrations.py checks that this revision and
``create_all`` give the same schema.
"""

# ruff: noqa: E501

from __future__ import annotations

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None

POSTGRESQL = (
    """
CREATE TABLE signals (
    id BIGSERIAL NOT NULL,
    mode VARCHAR(32) NOT NULL,
    dedup_key VARCHAR(64) NOT NULL,
    fingerprint VARCHAR(64) NOT NULL,
    source VARCHAR(48) NOT NULL,
    external_id VARCHAR(128) NOT NULL,
    strategy VARCHAR(64) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    action VARCHAR(32) NOT NULL,
    order_type VARCHAR(32) NOT NULL,
    price NUMERIC(38, 18),
    stop_loss NUMERIC(38, 18),
    take_profit NUMERIC(38, 18),
    trailing_stop_pct NUMERIC(38, 18),
    timeframe VARCHAR(32) NOT NULL,
    signal_ts TIMESTAMP WITH TIME ZONE NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE,
    meta JSONB NOT NULL,
    raw_payload JSONB,
    received_at TIMESTAMP WITH TIME ZONE NOT NULL,
    status VARCHAR(32) NOT NULL,
    status_reason VARCHAR(500),
    processed_at TIMESTAMP WITH TIME ZONE,
    CONSTRAINT pk_signals PRIMARY KEY (id),
    CONSTRAINT ck_signals_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT uq_signals_dedup_key UNIQUE (dedup_key),
    CONSTRAINT ck_signals_action CHECK (action IN ('buy', 'sell', 'close')),
    CONSTRAINT ck_signals_order_type CHECK (order_type IN ('market', 'limit')),
    CONSTRAINT ck_signals_timeframe CHECK (timeframe IN ('1m', '5m', '15m', '30m', '1h', '2h', '4h', '6h', '12h', '1d', '1w')),
    CONSTRAINT ck_signals_status CHECK (status IN ('received', 'rejected', 'approved', 'processed', 'error'))
)
""",
    """
CREATE INDEX ix_signals_status_received_at ON signals (status, received_at)
""",
    """
CREATE INDEX ix_signals_fingerprint_received_at ON signals (fingerprint, received_at)
""",
    """
CREATE TABLE equity_snapshots (
    id BIGSERIAL NOT NULL,
    mode VARCHAR(32) NOT NULL,
    ts TIMESTAMP WITH TIME ZONE NOT NULL,
    source VARCHAR(16) NOT NULL,
    equity NUMERIC(38, 18) NOT NULL,
    cash NUMERIC(38, 18) NOT NULL,
    positions_value NUMERIC(38, 18) NOT NULL,
    unrealized_pnl NUMERIC(38, 18) NOT NULL,
    realized_pnl_total NUMERIC(38, 18) NOT NULL,
    high_water_mark NUMERIC(38, 18) NOT NULL,
    drawdown_pct NUMERIC(38, 18) NOT NULL,
    CONSTRAINT pk_equity_snapshots PRIMARY KEY (id),
    CONSTRAINT ck_equity_snapshots_mode CHECK (mode IN ('paper', 'testnet', 'live'))
)
""",
    """
CREATE INDEX ix_equity_snapshots_mode_ts ON equity_snapshots (mode, ts)
""",
    """
CREATE TABLE capital_events (
    id BIGSERIAL NOT NULL,
    mode VARCHAR(32) NOT NULL,
    ts TIMESTAMP WITH TIME ZONE NOT NULL,
    kind VARCHAR(32) NOT NULL,
    amount NUMERIC(38, 18) NOT NULL,
    asset VARCHAR(16) NOT NULL,
    actor VARCHAR(64) NOT NULL,
    note VARCHAR(500),
    CONSTRAINT pk_capital_events PRIMARY KEY (id),
    CONSTRAINT ck_capital_events_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT ck_capital_events_kind CHECK (kind IN ('deposit', 'withdrawal', 'adjustment'))
)
""",
    """
CREATE TABLE system_state (
    id INTEGER NOT NULL,
    mode VARCHAR(32) NOT NULL,
    paused BOOLEAN NOT NULL,
    paused_at TIMESTAMP WITH TIME ZONE,
    paused_by VARCHAR(64),
    halted_until TIMESTAMP WITH TIME ZONE,
    halt_reason VARCHAR(200),
    locked BOOLEAN NOT NULL,
    locked_at TIMESTAMP WITH TIME ZONE,
    lock_reason VARCHAR(200),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_by VARCHAR(64) NOT NULL,
    version INTEGER NOT NULL,
    CONSTRAINT pk_system_state PRIMARY KEY (id),
    CONSTRAINT ck_system_state_singleton CHECK (id = 1),
    CONSTRAINT ck_system_state_mode CHECK (mode IN ('paper', 'testnet', 'live'))
)
""",
    """
CREATE TABLE commands (
    id BIGSERIAL NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    user_id BIGINT NOT NULL,
    chat_id BIGINT NOT NULL,
    name VARCHAR(32) NOT NULL,
    args JSONB NOT NULL,
    status VARCHAR(32) NOT NULL,
    requires_confirmation BOOLEAN NOT NULL,
    confirmation_token VARCHAR(32),
    confirmed_at TIMESTAMP WITH TIME ZONE,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    started_at TIMESTAMP WITH TIME ZONE,
    finished_at TIMESTAMP WITH TIME ZONE,
    result JSONB,
    error VARCHAR(500),
    CONSTRAINT pk_commands PRIMARY KEY (id),
    CONSTRAINT ck_commands_status CHECK (status IN ('pending_confirmation', 'queued', 'executing', 'done', 'failed', 'expired', 'cancelled')),
    CONSTRAINT uq_commands_confirmation_token UNIQUE (confirmation_token)
)
""",
    """
CREATE INDEX ix_commands_status_created_at ON commands (status, created_at)
""",
    """
CREATE TABLE notifications (
    id BIGSERIAL NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    priority VARCHAR(32) NOT NULL,
    kind VARCHAR(32) NOT NULL,
    body TEXT NOT NULL,
    status VARCHAR(32) NOT NULL,
    attempts INTEGER NOT NULL,
    sent_at TIMESTAMP WITH TIME ZONE,
    last_error VARCHAR(500),
    throttle_key VARCHAR(64),
    CONSTRAINT pk_notifications PRIMARY KEY (id),
    CONSTRAINT ck_notifications_priority CHECK (priority IN ('info', 'warning', 'critical')),
    CONSTRAINT ck_notifications_status CHECK (status IN ('pending', 'sent', 'failed'))
)
""",
    """
CREATE INDEX ix_notifications_status_created_at ON notifications (status, created_at)
""",
    """
CREATE TABLE events (
    id BIGSERIAL NOT NULL,
    ts TIMESTAMP WITH TIME ZONE NOT NULL,
    mode VARCHAR(32),
    actor VARCHAR(64) NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    entity_type VARCHAR(32),
    entity_id VARCHAR(64),
    data JSONB NOT NULL,
    CONSTRAINT pk_events PRIMARY KEY (id),
    CONSTRAINT ck_events_mode CHECK (mode IN ('paper', 'testnet', 'live'))
)
""",
    """
CREATE INDEX ix_events_ts ON events (ts)
""",
    """
CREATE INDEX ix_events_entity ON events (entity_type, entity_id)
""",
    """
CREATE TABLE heartbeats (
    component VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    started_at TIMESTAMP WITH TIME ZONE NOT NULL,
    last_beat_at TIMESTAMP WITH TIME ZONE NOT NULL,
    pid INTEGER,
    app_version VARCHAR(32),
    details JSONB NOT NULL,
    CONSTRAINT pk_heartbeats PRIMARY KEY (component)
)
""",
    """
CREATE TABLE runtime_settings (
    key VARCHAR(128) NOT NULL,
    value JSONB NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_by VARCHAR(64) NOT NULL,
    CONSTRAINT pk_runtime_settings PRIMARY KEY (key)
)
""",
    """
CREATE TABLE risk_decisions (
    id BIGSERIAL NOT NULL,
    mode VARCHAR(32) NOT NULL,
    signal_id BIGINT,
    command_id BIGINT,
    decided_at TIMESTAMP WITH TIME ZONE NOT NULL,
    approved BOOLEAN NOT NULL,
    checks JSONB NOT NULL,
    inputs JSONB NOT NULL,
    equity NUMERIC(38, 18),
    risk_amount NUMERIC(38, 18),
    risk_pct NUMERIC(38, 18),
    quantity NUMERIC(38, 18),
    entry_price NUMERIC(38, 18),
    stop_loss NUMERIC(38, 18),
    take_profit NUMERIC(38, 18),
    notional NUMERIC(38, 18),
    config_hash VARCHAR(64) NOT NULL,
    CONSTRAINT pk_risk_decisions PRIMARY KEY (id),
    CONSTRAINT ck_risk_decisions_has_origin CHECK (signal_id IS NOT NULL OR command_id IS NOT NULL),
    CONSTRAINT ck_risk_decisions_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT fk_risk_decisions_signal_id_signals FOREIGN KEY(signal_id) REFERENCES signals (id),
    CONSTRAINT fk_risk_decisions_command_id_commands FOREIGN KEY(command_id) REFERENCES commands (id)
)
""",
    """
CREATE INDEX ix_risk_decisions_command_id ON risk_decisions (command_id)
""",
    """
CREATE INDEX ix_risk_decisions_signal_id ON risk_decisions (signal_id)
""",
    """
CREATE TABLE positions (
    id BIGSERIAL NOT NULL,
    mode VARCHAR(32) NOT NULL,
    venue VARCHAR(32) NOT NULL,
    strategy VARCHAR(64) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    side VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    quantity NUMERIC(38, 18) NOT NULL,
    avg_entry_price NUMERIC(38, 18),
    initial_stop_loss NUMERIC(38, 18),
    stop_loss NUMERIC(38, 18),
    take_profit NUMERIC(38, 18),
    trailing_stop_pct NUMERIC(38, 18),
    trail_high NUMERIC(38, 18),
    risk_amount NUMERIC(38, 18),
    cost_basis_quote NUMERIC(38, 18) NOT NULL,
    entry_fees_quote NUMERIC(38, 18) NOT NULL,
    exit_fees_quote NUMERIC(38, 18) NOT NULL,
    realized_pnl NUMERIC(38, 18) NOT NULL,
    dust_quantity NUMERIC(38, 18) NOT NULL,
    opened_at TIMESTAMP WITH TIME ZONE,
    closed_at TIMESTAMP WITH TIME ZONE,
    close_reason VARCHAR(32),
    open_signal_id BIGINT,
    close_signal_id BIGINT,
    risk_decision_id BIGINT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    version INTEGER NOT NULL,
    CONSTRAINT pk_positions PRIMARY KEY (id),
    CONSTRAINT ck_positions_closed_has_timestamp CHECK (status <> 'closed' OR closed_at IS NOT NULL),
    CONSTRAINT ck_positions_quantity_non_negative CHECK (quantity >= 0),
    CONSTRAINT ck_positions_dust_non_negative CHECK (dust_quantity >= 0),
    CONSTRAINT ck_positions_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT ck_positions_side CHECK (side IN ('long', 'short')),
    CONSTRAINT ck_positions_status CHECK (status IN ('opening', 'open', 'closing', 'closed', 'needs_attention')),
    CONSTRAINT ck_positions_close_reason CHECK (close_reason IN ('stop_loss', 'take_profit', 'trailing_stop', 'signal', 'manual', 'kill_switch', 'not_filled', 'protection_failed', 'reconciliation')),
    CONSTRAINT fk_positions_open_signal_id_signals FOREIGN KEY(open_signal_id) REFERENCES signals (id),
    CONSTRAINT fk_positions_close_signal_id_signals FOREIGN KEY(close_signal_id) REFERENCES signals (id),
    CONSTRAINT fk_positions_risk_decision_id_risk_decisions FOREIGN KEY(risk_decision_id) REFERENCES risk_decisions (id)
)
""",
    """
CREATE INDEX ix_positions_risk_decision_id ON positions (risk_decision_id)
""",
    """
CREATE INDEX ix_positions_close_signal_id ON positions (close_signal_id)
""",
    """
CREATE UNIQUE INDEX uq_positions_active_slot ON positions (mode, venue, strategy, symbol) WHERE status <> 'closed'
""",
    """
CREATE INDEX ix_positions_mode_status ON positions (mode, status)
""",
    """
CREATE INDEX ix_positions_open_signal_id ON positions (open_signal_id)
""",
    """
CREATE TABLE orders (
    id BIGSERIAL NOT NULL,
    mode VARCHAR(32) NOT NULL,
    venue VARCHAR(32) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    client_order_id VARCHAR(36) NOT NULL,
    exchange_order_id VARCHAR(64),
    list_client_order_id VARCHAR(36),
    exchange_order_list_id VARCHAR(64),
    position_id BIGINT NOT NULL,
    risk_decision_id BIGINT,
    role VARCHAR(32) NOT NULL,
    side VARCHAR(32) NOT NULL,
    order_type VARCHAR(32) NOT NULL,
    time_in_force VARCHAR(32),
    quantity NUMERIC(38, 18) NOT NULL,
    price NUMERIC(38, 18),
    stop_price NUMERIC(38, 18),
    trailing_delta_bips INTEGER,
    status VARCHAR(32) NOT NULL,
    filled_quantity NUMERIC(38, 18) NOT NULL,
    avg_fill_price NUMERIC(38, 18),
    fees_quote NUMERIC(38, 18) NOT NULL,
    attempts INTEGER NOT NULL,
    last_error_code VARCHAR(32),
    last_error VARCHAR(500),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    submitted_at TIMESTAMP WITH TIME ZONE,
    completed_at TIMESTAMP WITH TIME ZONE,
    last_checked_at TIMESTAMP WITH TIME ZONE,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    version INTEGER NOT NULL,
    CONSTRAINT pk_orders PRIMARY KEY (id),
    CONSTRAINT ck_orders_quantity_positive CHECK (quantity > 0),
    CONSTRAINT ck_orders_filled_within_quantity CHECK (filled_quantity >= 0 AND filled_quantity <= quantity),
    CONSTRAINT ck_orders_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT uq_orders_client_order_id UNIQUE (client_order_id),
    CONSTRAINT fk_orders_position_id_positions FOREIGN KEY(position_id) REFERENCES positions (id),
    CONSTRAINT fk_orders_risk_decision_id_risk_decisions FOREIGN KEY(risk_decision_id) REFERENCES risk_decisions (id),
    CONSTRAINT ck_orders_role CHECK (role IN ('entry', 'exit', 'stop_loss', 'take_profit')),
    CONSTRAINT ck_orders_side CHECK (side IN ('buy', 'sell')),
    CONSTRAINT ck_orders_order_type CHECK (order_type IN ('market', 'limit', 'limit_maker', 'stop_loss', 'stop_loss_limit', 'take_profit', 'take_profit_limit')),
    CONSTRAINT ck_orders_time_in_force CHECK (time_in_force IN ('gtc', 'ioc', 'fok')),
    CONSTRAINT ck_orders_status CHECK (status IN ('intent', 'submitting', 'unknown', 'open', 'partially_filled', 'filled', 'canceled', 'rejected', 'expired', 'not_found'))
)
""",
    """
CREATE INDEX ix_orders_mode_symbol_status ON orders (mode, symbol, status)
""",
    """
CREATE INDEX ix_orders_position_id ON orders (position_id)
""",
    """
CREATE INDEX ix_orders_risk_decision_id ON orders (risk_decision_id)
""",
    """
CREATE INDEX ix_orders_list_client_order_id ON orders (list_client_order_id)
""",
    """
CREATE INDEX ix_orders_status ON orders (status)
""",
    """
CREATE TABLE fills (
    id BIGSERIAL NOT NULL,
    mode VARCHAR(32) NOT NULL,
    venue VARCHAR(32) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    order_id BIGINT NOT NULL,
    exchange_trade_id VARCHAR(64) NOT NULL,
    price NUMERIC(38, 18) NOT NULL,
    quantity NUMERIC(38, 18) NOT NULL,
    quote_quantity NUMERIC(38, 18) NOT NULL,
    fee NUMERIC(38, 18) NOT NULL,
    fee_asset VARCHAR(16) NOT NULL,
    fee_quote NUMERIC(38, 18),
    is_maker BOOLEAN NOT NULL,
    filled_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    CONSTRAINT pk_fills PRIMARY KEY (id),
    CONSTRAINT ck_fills_positive_price_quantity CHECK (price > 0 AND quantity > 0),
    CONSTRAINT ck_fills_fee_non_negative CHECK (fee >= 0),
    CONSTRAINT ck_fills_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT fk_fills_order_id_orders FOREIGN KEY(order_id) REFERENCES orders (id)
)
""",
    """
CREATE UNIQUE INDEX uq_fills_exchange_trade ON fills (mode, venue, symbol, exchange_trade_id)
""",
    """
CREATE INDEX ix_fills_order_id ON fills (order_id)
""",
)

SQLITE = (
    """
CREATE TABLE signals (
    id INTEGER NOT NULL,
    mode VARCHAR(32) NOT NULL,
    dedup_key VARCHAR(64) NOT NULL,
    fingerprint VARCHAR(64) NOT NULL,
    source VARCHAR(48) NOT NULL,
    external_id VARCHAR(128) NOT NULL,
    strategy VARCHAR(64) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    action VARCHAR(32) NOT NULL,
    order_type VARCHAR(32) NOT NULL,
    price VARCHAR(64),
    stop_loss VARCHAR(64),
    take_profit VARCHAR(64),
    trailing_stop_pct VARCHAR(64),
    timeframe VARCHAR(32) NOT NULL,
    signal_ts DATETIME NOT NULL,
    expires_at DATETIME,
    meta JSON NOT NULL,
    raw_payload JSON,
    received_at DATETIME NOT NULL,
    status VARCHAR(32) NOT NULL,
    status_reason VARCHAR(500),
    processed_at DATETIME,
    CONSTRAINT pk_signals PRIMARY KEY (id),
    CONSTRAINT ck_signals_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT uq_signals_dedup_key UNIQUE (dedup_key),
    CONSTRAINT ck_signals_action CHECK (action IN ('buy', 'sell', 'close')),
    CONSTRAINT ck_signals_order_type CHECK (order_type IN ('market', 'limit')),
    CONSTRAINT ck_signals_timeframe CHECK (timeframe IN ('1m', '5m', '15m', '30m', '1h', '2h', '4h', '6h', '12h', '1d', '1w')),
    CONSTRAINT ck_signals_status CHECK (status IN ('received', 'rejected', 'approved', 'processed', 'error'))
)
""",
    """
CREATE INDEX ix_signals_status_received_at ON signals (status, received_at)
""",
    """
CREATE INDEX ix_signals_fingerprint_received_at ON signals (fingerprint, received_at)
""",
    """
CREATE TABLE equity_snapshots (
    id INTEGER NOT NULL,
    mode VARCHAR(32) NOT NULL,
    ts DATETIME NOT NULL,
    source VARCHAR(16) NOT NULL,
    equity VARCHAR(64) NOT NULL,
    cash VARCHAR(64) NOT NULL,
    positions_value VARCHAR(64) NOT NULL,
    unrealized_pnl VARCHAR(64) NOT NULL,
    realized_pnl_total VARCHAR(64) NOT NULL,
    high_water_mark VARCHAR(64) NOT NULL,
    drawdown_pct VARCHAR(64) NOT NULL,
    CONSTRAINT pk_equity_snapshots PRIMARY KEY (id),
    CONSTRAINT ck_equity_snapshots_mode CHECK (mode IN ('paper', 'testnet', 'live'))
)
""",
    """
CREATE INDEX ix_equity_snapshots_mode_ts ON equity_snapshots (mode, ts)
""",
    """
CREATE TABLE capital_events (
    id INTEGER NOT NULL,
    mode VARCHAR(32) NOT NULL,
    ts DATETIME NOT NULL,
    kind VARCHAR(32) NOT NULL,
    amount VARCHAR(64) NOT NULL,
    asset VARCHAR(16) NOT NULL,
    actor VARCHAR(64) NOT NULL,
    note VARCHAR(500),
    CONSTRAINT pk_capital_events PRIMARY KEY (id),
    CONSTRAINT ck_capital_events_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT ck_capital_events_kind CHECK (kind IN ('deposit', 'withdrawal', 'adjustment'))
)
""",
    """
CREATE TABLE system_state (
    id INTEGER NOT NULL,
    mode VARCHAR(32) NOT NULL,
    paused BOOLEAN NOT NULL,
    paused_at DATETIME,
    paused_by VARCHAR(64),
    halted_until DATETIME,
    halt_reason VARCHAR(200),
    locked BOOLEAN NOT NULL,
    locked_at DATETIME,
    lock_reason VARCHAR(200),
    updated_at DATETIME NOT NULL,
    updated_by VARCHAR(64) NOT NULL,
    version INTEGER NOT NULL,
    CONSTRAINT pk_system_state PRIMARY KEY (id),
    CONSTRAINT ck_system_state_singleton CHECK (id = 1),
    CONSTRAINT ck_system_state_mode CHECK (mode IN ('paper', 'testnet', 'live'))
)
""",
    """
CREATE TABLE commands (
    id INTEGER NOT NULL,
    created_at DATETIME NOT NULL,
    user_id BIGINT NOT NULL,
    chat_id BIGINT NOT NULL,
    name VARCHAR(32) NOT NULL,
    args JSON NOT NULL,
    status VARCHAR(32) NOT NULL,
    requires_confirmation BOOLEAN NOT NULL,
    confirmation_token VARCHAR(32),
    confirmed_at DATETIME,
    expires_at DATETIME NOT NULL,
    started_at DATETIME,
    finished_at DATETIME,
    result JSON,
    error VARCHAR(500),
    CONSTRAINT pk_commands PRIMARY KEY (id),
    CONSTRAINT ck_commands_status CHECK (status IN ('pending_confirmation', 'queued', 'executing', 'done', 'failed', 'expired', 'cancelled')),
    CONSTRAINT uq_commands_confirmation_token UNIQUE (confirmation_token)
)
""",
    """
CREATE INDEX ix_commands_status_created_at ON commands (status, created_at)
""",
    """
CREATE TABLE notifications (
    id INTEGER NOT NULL,
    created_at DATETIME NOT NULL,
    priority VARCHAR(32) NOT NULL,
    kind VARCHAR(32) NOT NULL,
    body TEXT NOT NULL,
    status VARCHAR(32) NOT NULL,
    attempts INTEGER NOT NULL,
    sent_at DATETIME,
    last_error VARCHAR(500),
    throttle_key VARCHAR(64),
    CONSTRAINT pk_notifications PRIMARY KEY (id),
    CONSTRAINT ck_notifications_priority CHECK (priority IN ('info', 'warning', 'critical')),
    CONSTRAINT ck_notifications_status CHECK (status IN ('pending', 'sent', 'failed'))
)
""",
    """
CREATE INDEX ix_notifications_status_created_at ON notifications (status, created_at)
""",
    """
CREATE TABLE events (
    id INTEGER NOT NULL,
    ts DATETIME NOT NULL,
    mode VARCHAR(32),
    actor VARCHAR(64) NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    entity_type VARCHAR(32),
    entity_id VARCHAR(64),
    data JSON NOT NULL,
    CONSTRAINT pk_events PRIMARY KEY (id),
    CONSTRAINT ck_events_mode CHECK (mode IN ('paper', 'testnet', 'live'))
)
""",
    """
CREATE INDEX ix_events_ts ON events (ts)
""",
    """
CREATE INDEX ix_events_entity ON events (entity_type, entity_id)
""",
    """
CREATE TABLE heartbeats (
    component VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    started_at DATETIME NOT NULL,
    last_beat_at DATETIME NOT NULL,
    pid INTEGER,
    app_version VARCHAR(32),
    details JSON NOT NULL,
    CONSTRAINT pk_heartbeats PRIMARY KEY (component)
)
""",
    """
CREATE TABLE runtime_settings (
    "key" VARCHAR(128) NOT NULL,
    value JSON NOT NULL,
    updated_at DATETIME NOT NULL,
    updated_by VARCHAR(64) NOT NULL,
    CONSTRAINT pk_runtime_settings PRIMARY KEY ("key")
)
""",
    """
CREATE TABLE risk_decisions (
    id INTEGER NOT NULL,
    mode VARCHAR(32) NOT NULL,
    signal_id INTEGER,
    command_id INTEGER,
    decided_at DATETIME NOT NULL,
    approved BOOLEAN NOT NULL,
    checks JSON NOT NULL,
    inputs JSON NOT NULL,
    equity VARCHAR(64),
    risk_amount VARCHAR(64),
    risk_pct VARCHAR(64),
    quantity VARCHAR(64),
    entry_price VARCHAR(64),
    stop_loss VARCHAR(64),
    take_profit VARCHAR(64),
    notional VARCHAR(64),
    config_hash VARCHAR(64) NOT NULL,
    CONSTRAINT pk_risk_decisions PRIMARY KEY (id),
    CONSTRAINT ck_risk_decisions_has_origin CHECK (signal_id IS NOT NULL OR command_id IS NOT NULL),
    CONSTRAINT ck_risk_decisions_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT fk_risk_decisions_signal_id_signals FOREIGN KEY(signal_id) REFERENCES signals (id),
    CONSTRAINT fk_risk_decisions_command_id_commands FOREIGN KEY(command_id) REFERENCES commands (id)
)
""",
    """
CREATE INDEX ix_risk_decisions_command_id ON risk_decisions (command_id)
""",
    """
CREATE INDEX ix_risk_decisions_signal_id ON risk_decisions (signal_id)
""",
    """
CREATE TABLE positions (
    id INTEGER NOT NULL,
    mode VARCHAR(32) NOT NULL,
    venue VARCHAR(32) NOT NULL,
    strategy VARCHAR(64) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    side VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    quantity VARCHAR(64) NOT NULL,
    avg_entry_price VARCHAR(64),
    initial_stop_loss VARCHAR(64),
    stop_loss VARCHAR(64),
    take_profit VARCHAR(64),
    trailing_stop_pct VARCHAR(64),
    trail_high VARCHAR(64),
    risk_amount VARCHAR(64),
    cost_basis_quote VARCHAR(64) NOT NULL,
    entry_fees_quote VARCHAR(64) NOT NULL,
    exit_fees_quote VARCHAR(64) NOT NULL,
    realized_pnl VARCHAR(64) NOT NULL,
    dust_quantity VARCHAR(64) NOT NULL,
    opened_at DATETIME,
    closed_at DATETIME,
    close_reason VARCHAR(32),
    open_signal_id INTEGER,
    close_signal_id INTEGER,
    risk_decision_id INTEGER,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    version INTEGER NOT NULL,
    CONSTRAINT pk_positions PRIMARY KEY (id),
    CONSTRAINT ck_positions_closed_has_timestamp CHECK (status <> 'closed' OR closed_at IS NOT NULL),
    CONSTRAINT ck_positions_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT ck_positions_side CHECK (side IN ('long', 'short')),
    CONSTRAINT ck_positions_status CHECK (status IN ('opening', 'open', 'closing', 'closed', 'needs_attention')),
    CONSTRAINT ck_positions_close_reason CHECK (close_reason IN ('stop_loss', 'take_profit', 'trailing_stop', 'signal', 'manual', 'kill_switch', 'not_filled', 'protection_failed', 'reconciliation')),
    CONSTRAINT fk_positions_open_signal_id_signals FOREIGN KEY(open_signal_id) REFERENCES signals (id),
    CONSTRAINT fk_positions_close_signal_id_signals FOREIGN KEY(close_signal_id) REFERENCES signals (id),
    CONSTRAINT fk_positions_risk_decision_id_risk_decisions FOREIGN KEY(risk_decision_id) REFERENCES risk_decisions (id)
)
""",
    """
CREATE INDEX ix_positions_risk_decision_id ON positions (risk_decision_id)
""",
    """
CREATE INDEX ix_positions_close_signal_id ON positions (close_signal_id)
""",
    """
CREATE UNIQUE INDEX uq_positions_active_slot ON positions (mode, venue, strategy, symbol) WHERE status <> 'closed'
""",
    """
CREATE INDEX ix_positions_mode_status ON positions (mode, status)
""",
    """
CREATE INDEX ix_positions_open_signal_id ON positions (open_signal_id)
""",
    """
CREATE TABLE orders (
    id INTEGER NOT NULL,
    mode VARCHAR(32) NOT NULL,
    venue VARCHAR(32) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    client_order_id VARCHAR(36) NOT NULL,
    exchange_order_id VARCHAR(64),
    list_client_order_id VARCHAR(36),
    exchange_order_list_id VARCHAR(64),
    position_id INTEGER NOT NULL,
    risk_decision_id INTEGER,
    role VARCHAR(32) NOT NULL,
    side VARCHAR(32) NOT NULL,
    order_type VARCHAR(32) NOT NULL,
    time_in_force VARCHAR(32),
    quantity VARCHAR(64) NOT NULL,
    price VARCHAR(64),
    stop_price VARCHAR(64),
    trailing_delta_bips INTEGER,
    status VARCHAR(32) NOT NULL,
    filled_quantity VARCHAR(64) NOT NULL,
    avg_fill_price VARCHAR(64),
    fees_quote VARCHAR(64) NOT NULL,
    attempts INTEGER NOT NULL,
    last_error_code VARCHAR(32),
    last_error VARCHAR(500),
    created_at DATETIME NOT NULL,
    submitted_at DATETIME,
    completed_at DATETIME,
    last_checked_at DATETIME,
    updated_at DATETIME NOT NULL,
    version INTEGER NOT NULL,
    CONSTRAINT pk_orders PRIMARY KEY (id),
    CONSTRAINT ck_orders_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT uq_orders_client_order_id UNIQUE (client_order_id),
    CONSTRAINT fk_orders_position_id_positions FOREIGN KEY(position_id) REFERENCES positions (id),
    CONSTRAINT fk_orders_risk_decision_id_risk_decisions FOREIGN KEY(risk_decision_id) REFERENCES risk_decisions (id),
    CONSTRAINT ck_orders_role CHECK (role IN ('entry', 'exit', 'stop_loss', 'take_profit')),
    CONSTRAINT ck_orders_side CHECK (side IN ('buy', 'sell')),
    CONSTRAINT ck_orders_order_type CHECK (order_type IN ('market', 'limit', 'limit_maker', 'stop_loss', 'stop_loss_limit', 'take_profit', 'take_profit_limit')),
    CONSTRAINT ck_orders_time_in_force CHECK (time_in_force IN ('gtc', 'ioc', 'fok')),
    CONSTRAINT ck_orders_status CHECK (status IN ('intent', 'submitting', 'unknown', 'open', 'partially_filled', 'filled', 'canceled', 'rejected', 'expired', 'not_found'))
)
""",
    """
CREATE INDEX ix_orders_mode_symbol_status ON orders (mode, symbol, status)
""",
    """
CREATE INDEX ix_orders_position_id ON orders (position_id)
""",
    """
CREATE INDEX ix_orders_risk_decision_id ON orders (risk_decision_id)
""",
    """
CREATE INDEX ix_orders_list_client_order_id ON orders (list_client_order_id)
""",
    """
CREATE INDEX ix_orders_status ON orders (status)
""",
    """
CREATE TABLE fills (
    id INTEGER NOT NULL,
    mode VARCHAR(32) NOT NULL,
    venue VARCHAR(32) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    order_id INTEGER NOT NULL,
    exchange_trade_id VARCHAR(64) NOT NULL,
    price VARCHAR(64) NOT NULL,
    quantity VARCHAR(64) NOT NULL,
    quote_quantity VARCHAR(64) NOT NULL,
    fee VARCHAR(64) NOT NULL,
    fee_asset VARCHAR(16) NOT NULL,
    fee_quote VARCHAR(64),
    is_maker BOOLEAN NOT NULL,
    filled_at DATETIME NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_fills PRIMARY KEY (id),
    CONSTRAINT ck_fills_mode CHECK (mode IN ('paper', 'testnet', 'live')),
    CONSTRAINT fk_fills_order_id_orders FOREIGN KEY(order_id) REFERENCES orders (id)
)
""",
    """
CREATE UNIQUE INDEX uq_fills_exchange_trade ON fills (mode, venue, symbol, exchange_trade_id)
""",
    """
CREATE INDEX ix_fills_order_id ON fills (order_id)
""",
)


def upgrade() -> None:
    statements = POSTGRESQL if op.get_bind().dialect.name == "postgresql" else SQLITE
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("the baseline is not undone: restore a backup instead")
