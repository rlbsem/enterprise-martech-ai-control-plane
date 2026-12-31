CREATE TABLE cp.job_trace_context (
 id uuid PRIMARY KEY REFERENCES cp.proposals,
 traceparent text NOT NULL,
 tracestate text,
 destination text,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 first_uncertain_at timestamptz,
 recovered_at timestamptz
);
GRANT SELECT,INSERT,UPDATE ON cp.job_trace_context TO control_app;
