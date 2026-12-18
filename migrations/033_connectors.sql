-- =============================================================================
-- The outside services a user signs in to from the app (Notion, Todoist, ...).
-- One row per user and service. `grant_encrypted` holds the tokens and the client
-- they belong to, encrypted by the API before they get here. No policy on purpose:
-- only the service role reads this table, and the app sees who is connected through
-- the API. `needs_reconnect_at` is set when the service stops honouring the link.
-- =============================================================================

CREATE TABLE kwami_connectors (
    user_id            uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    connector          text NOT NULL,
    grant_encrypted    text NOT NULL,
    needs_reconnect_at timestamptz,
    connected_at       timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, connector)
);

ALTER TABLE kwami_connectors ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON kwami_connectors FROM anon, authenticated;
