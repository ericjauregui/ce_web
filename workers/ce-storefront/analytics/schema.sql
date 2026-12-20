CREATE TABLE IF NOT EXISTS site_analytics_events (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	occurred_at DATETIME NOT NULL,
	session_id_hash VARCHAR(64) NOT NULL,
	event_type VARCHAR(24) NOT NULL,
	page_path VARCHAR(255) NOT NULL,
	page_context VARCHAR(80),
	click_target VARCHAR(264),
	referrer_host VARCHAR(253),
	utm_source VARCHAR(80),
	utm_medium VARCHAR(80),
	utm_campaign VARCHAR(80),
	duration_seconds INTEGER,
	field_key VARCHAR(40),

	CONSTRAINT ck_site_analytics_events_type CHECK (event_type IN ('page_view', 'click', 'page_duration', 'checkout_field')),
	CONSTRAINT ck_site_analytics_events_click_target CHECK ((event_type IN ('page_view', 'page_duration', 'checkout_field') AND click_target IS NULL) OR (event_type = 'click' AND click_target IS NOT NULL)),
	CONSTRAINT ck_site_analytics_events_duration CHECK ((event_type = 'page_duration' AND duration_seconds BETWEEN 1 AND 1800) OR (event_type <> 'page_duration' AND duration_seconds IS NULL)),
	CONSTRAINT ck_site_analytics_events_checkout_field CHECK ((event_type = 'checkout_field' AND field_key IN ('name', 'company', 'phone', 'email', 'address_line_1', 'address_line_2', 'city', 'state', 'postal_code', 'country')) OR (event_type <> 'checkout_field' AND field_key IS NULL))
);
CREATE INDEX IF NOT EXISTS ix_site_analytics_events_occurred_at ON site_analytics_events (occurred_at);
CREATE INDEX IF NOT EXISTS ix_site_analytics_events_session_id ON site_analytics_events (session_id_hash, id);
CREATE TABLE IF NOT EXISTS site_request_status_daily_counts (
	event_date DATE NOT NULL,
	page_path VARCHAR(255) NOT NULL,
	status_code INTEGER NOT NULL,
	request_count INTEGER NOT NULL,
	PRIMARY KEY (event_date, page_path, status_code),
	CONSTRAINT ck_site_request_status_code CHECK (status_code IN (200, 404)),
	CONSTRAINT ck_site_request_count_positive CHECK (request_count > 0)
);
CREATE TABLE IF NOT EXISTS legacy_site_request_status_daily_counts (
	event_date DATE NOT NULL,
	page_path VARCHAR(255) NOT NULL,
	status_code INTEGER NOT NULL,
	request_count INTEGER NOT NULL,
	PRIMARY KEY (event_date, page_path, status_code),
	CONSTRAINT ck_site_request_count_positive CHECK (request_count > 0),
	CONSTRAINT ck_site_request_status_code CHECK (status_code IN (200, 404))
);
CREATE TABLE IF NOT EXISTS site_request_status_receipts (
	event_id VARCHAR(36) NOT NULL,
	event_date DATE NOT NULL,
	page_path TEXT, status_code INTEGER, PRIMARY KEY (event_id)
);
CREATE INDEX IF NOT EXISTS ix_site_request_status_receipts_event_date ON site_request_status_receipts (event_date);
CREATE TABLE IF NOT EXISTS connect_event_counts (
	event_date DATE NOT NULL,
	trade_show_key VARCHAR(80) NOT NULL,
	trade_show_name VARCHAR(160) NOT NULL,
	booth VARCHAR(80) NOT NULL,
	action VARCHAR(24) NOT NULL,
	count INTEGER NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (event_date, trade_show_key, booth, action)
);
CREATE TABLE IF NOT EXISTS legacy_connect_event_counts (
	event_date DATE NOT NULL,
	trade_show_key VARCHAR(80) NOT NULL,
	trade_show_name VARCHAR(160) NOT NULL,
	booth VARCHAR(80) NOT NULL,
	action VARCHAR(24) NOT NULL,
	count INTEGER NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (event_date, trade_show_key, booth, action)
);
CREATE TABLE IF NOT EXISTS checkout_confirmations (
	fingerprint VARCHAR NOT NULL,
	submitted_at DATETIME NOT NULL,
	checkout VARCHAR,
	PRIMARY KEY (fingerprint)
);
CREATE INDEX IF NOT EXISTS ix_checkout_confirmations_checkout ON checkout_confirmations (checkout);
CREATE INDEX IF NOT EXISTS ix_checkout_confirmations_submitted_at ON checkout_confirmations (submitted_at);
CREATE VIEW IF NOT EXISTS all_connect_counts AS
 SELECT * FROM connect_event_counts UNION ALL SELECT * FROM legacy_connect_event_counts;
CREATE VIEW IF NOT EXISTS all_request_counts AS
 SELECT * FROM site_request_status_daily_counts UNION ALL SELECT * FROM legacy_site_request_status_daily_counts;
CREATE TRIGGER IF NOT EXISTS accept_status AFTER INSERT ON site_request_status_receipts
WHEN NEW.page_path IS NOT NULL
BEGIN
 INSERT INTO site_request_status_daily_counts VALUES (NEW.event_date, NEW.page_path, NEW.status_code, 1)
 ON CONFLICT(event_date,page_path,status_code) DO UPDATE SET request_count=request_count+1;
END;
