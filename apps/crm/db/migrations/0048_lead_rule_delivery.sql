BEGIN;

-- The core event contains IDs only. All form channels insert into lead_submission.
CREATE TABLE lead_created_event (
    submission_id bigint PRIMARY KEY REFERENCES lead_submission(id) ON DELETE CASCADE,
    happened_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX lead_created_event_time ON lead_created_event(happened_at);
CREATE FUNCTION record_lead_created_event() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO lead_created_event(submission_id) VALUES (NEW.id);
    RETURN NEW;
END;
$$;
CREATE TRIGGER record_lead_created_event AFTER INSERT ON lead_submission
FOR EACH ROW EXECUTE FUNCTION record_lead_created_event();

CREATE TABLE lead_mail_ownership (
    site_id bigint PRIMARY KEY REFERENCES site(id) ON DELETE CASCADE,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    mail_since timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE lead_email_rule (
    id bigserial PRIMARY KEY,
    site_id bigint NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    form_id bigint REFERENCES lead_form_definition(id) ON DELETE CASCADE,
    name varchar(120) NOT NULL,
    kind varchar(12) NOT NULL CHECK (kind IN ('new','overdue')),
    delay_minutes integer NOT NULL CHECK (delay_minutes BETWEEN 1 AND 525600),
    recipients text NOT NULL,
    subject varchar(240) NOT NULL,
    body text NOT NULL,
    enabled boolean NOT NULL DEFAULT false,
    since timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE lead_rule_delivery (
    id bigserial PRIMARY KEY,
    site_id bigint NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    rule_id bigint REFERENCES lead_email_rule(id) ON DELETE CASCADE,
    submission_id bigint REFERENCES lead_submission(id) ON DELETE CASCADE,
    recipient varchar(254) NOT NULL,
    test_ticket uuid,
    subject varchar(240) NOT NULL DEFAULT '',
    body text NOT NULL DEFAULT '',
    status varchar(16) NOT NULL CHECK (status IN ('queued','handoff','accepted','failed','unknown','cancelled','unconfigured')),
    reason varchar(200) NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((rule_id IS NULL) = (submission_id IS NULL)),
    UNIQUE (rule_id,submission_id,recipient),
    UNIQUE (site_id,test_ticket)
);
CREATE INDEX lead_rule_delivery_queue ON lead_rule_delivery(id) WHERE status='queued';
CREATE INDEX lead_rule_delivery_site ON lead_rule_delivery(site_id,id DESC);
-- Respect the existing anonymization path and remove retained copies of outgoing content.
CREATE FUNCTION redact_lead_rule_mail() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE lead_rule_delivery SET subject='',body='',
        status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END
    WHERE submission_id=NEW.id;
    RETURN NEW;
END;
$$;
CREATE TRIGGER redact_lead_rule_mail AFTER UPDATE OF config_json ON lead_submission
FOR EACH ROW WHEN (NEW.config_json @> '{"privacy_deleted":true}'::jsonb AND
    NOT COALESCE(OLD.config_json @> '{"privacy_deleted":true}'::jsonb,false))
EXECUTE FUNCTION redact_lead_rule_mail();

COMMIT;
