-- A chemist's standing order: arriving data they consented, in advance, to have acted on
-- (D-2026-12-22-a-standing-order-is-autonomy-a-chemist-signed).
--
-- Every other unattended job in this system ingests, indexes, evicts or reports. An order is the
-- one row that makes arriving data start an **agent turn** — with its owner's full write surface,
-- choosing its own tools, including every durable launcher. The plan gate cannot stand in front of
-- it, because there is no person at 02:00; the consent is this row, which is why `max_fires` and
-- `expires_at` are `NOT NULL` with no default and why `instruction` is stored verbatim.
--
-- **`owner` is who every fired turn acts as**, and `roles` + `role_claim` are the entitlements it
-- carries: the roles held when the order was signed, beside an HMAC over (actor, roles)
-- (`core/role_claim.py`), verified before any role is granted. The same mechanism every durable
-- launch uses, because a workflow payload is relayed data.
--
-- **That claim has no expiry, and there is no live role source to check it against.** Roles reach
-- this system only in a token; nothing a background worker can ask holds them. So an order keeps
-- its signer's entitlements until it expires, even if they are revoked first. `expires_at` and
-- `max_fires` are what stand in for revocation, which is why neither has a default.
--
-- **`cursor` is a `reaction_records.first_seen` watermark**, set to `now()` at creation so an order
-- acts on what arrives *after* it was signed and never on the standing corpus. It advances after a
-- fire is delivered, never before: a crash re-fires rather than silently skipping, and the fire cap
-- bounds what a re-fire can cost. The upsert preserves `first_seen`, so an amended entry does not
-- re-fire.
--
-- **`fires_used` is spent consent, and it only goes up.** It counts fires started, not fires that
-- answered: a turn that errored still spent a share of what its owner agreed to. An order at its cap
-- or past `expires_at` is disabled in place with `disabled_reason`, rather than deleted, so a
-- chemist asking "why did this stop" is answered by the row.
--
-- Rows are the owner's: `DELETE /standing-orders/{id}` is owner-scoped, and erasing a person takes
-- their orders. No foreign key to `session_owners` — an order outlives the conversation that
-- created it, which is the whole reason it is per person and not per session (the shape
-- `subscriptions` (017) has, for the same reason).
CREATE TABLE IF NOT EXISTS standing_orders (
    id              BIGSERIAL   PRIMARY KEY,
    owner           TEXT        NOT NULL,
    -- The entitlements the order carries, and the HMAC binding them to `owner`. An empty array is
    -- "signed with no entitlements", a true statement about a dev deployment and not a missing
    -- value; an empty claim grants no roles at all (`role_claim.verified_roles`).
    roles           TEXT[]      NOT NULL DEFAULT '{}',
    role_claim      TEXT        NOT NULL DEFAULT '',
    -- What the chemist wants done, in their own words. Read by the fired turn as its task.
    instruction     TEXT        NOT NULL,
    -- Which arrivals match. All three are ANDed; empty or NULL means "do not narrow on this".
    -- `scope_terms` is matched as `gather_evidence` matches, so a chemist phrases it the same way.
    scope_project   TEXT,
    scope_source    TEXT,
    scope_terms     TEXT        NOT NULL DEFAULT '',
    -- The consented population of turns. Both required: an order with no ceiling is exactly what
    -- this table exists not to represent.
    max_fires       INTEGER     NOT NULL CHECK (max_fires > 0),
    fires_used      INTEGER     NOT NULL DEFAULT 0 CHECK (fires_used >= 0),
    expires_at      TIMESTAMPTZ NOT NULL,
    -- The `first_seen` watermark. Not nullable: an order with no floor would act on the corpus.
    cursor          TIMESTAMPTZ NOT NULL,
    -- How many records one fire may carry into its turn, so a bulk backfill arriving under an
    -- order does not put ten thousand ids in one prompt. Bounded by the deployment's own ceiling at
    -- read time; stored so a reader can see what the order was signed with.
    max_records     INTEGER     NOT NULL DEFAULT 20 CHECK (max_records > 0),
    enabled         BOOLEAN     NOT NULL DEFAULT TRUE,
    -- Why it stopped, when it stopped itself: 'cap', 'expired', 'entitlement', 'cancelled', or a
    -- sentence. Empty while it runs.
    disabled_reason TEXT        NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_fired_at   TIMESTAMPTZ
);

-- The sweep's read: every order still live, oldest first. Partial on `enabled`, because a disabled
-- order is history and the sweep must not pay for it.
CREATE INDEX IF NOT EXISTS standing_orders_live
    ON standing_orders (id) WHERE enabled;

-- A person's own orders, for `GET /standing-orders` and `list_standing_orders`.
CREATE INDEX IF NOT EXISTS standing_orders_owner ON standing_orders (owner);

-- The arrival order the sweep reads by. `reaction_records` (052) is indexed on
-- `(project, performed_at)` — the eligibility narrowing — and on nothing that answers "what landed
-- since this timestamp", which is the one question an order asks. Without it every fire is a
-- sequential scan of the corpus.
--
-- `first_seen`, not `last_seen`: an amended entry is not an arrival (see above).
CREATE INDEX IF NOT EXISTS reaction_records_first_seen
    ON reaction_records (first_seen);

COMMENT ON TABLE standing_orders IS
    'A chemist''s advance consent for arriving data to start an unsupervised agent turn as them, '
    'bounded by scope, fire count and expiry (D-2026-12-22). owner is who the turn acts as; roles '
    'is an audit snapshot and never an entitlement.';

COMMENT ON COLUMN standing_orders.cursor IS
    'reaction_records.first_seen watermark, set to now() at creation so an order never acts on the '
    'corpus that predates it; advanced after a fire is delivered, so a crash re-fires.';

COMMENT ON COLUMN standing_orders.roles IS
    'The entitlements the fired turn carries, bound to owner by role_claim (core/role_claim.py) '
    'and verified before any is granted. The claim does not expire and no live role source exists, '
    'so expires_at and max_fires are what stand in for revocation.';

SELECT chemclaw_scope_table('standing_orders');
