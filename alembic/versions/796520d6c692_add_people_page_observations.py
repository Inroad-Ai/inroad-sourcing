"""add people page observations

Revision ID: 796520d6c692
Revises: b06e02a4656b
Create Date: 2026-10-21


PR #8 Stage 4.5 (D20): sourcing.people_page_observations, one row per
qualifying scan of a people page - fetched in the attempt that wrote it,
confidently and fully parsed, under that attempt's fenced lease. Absence
transitions are derived from these rows, never from a revision's
observation window (DESIGN.md section 23).

- One additive table, append-only (people_row_guard, only the run FK may be
  cleared by its SET NULL) and TRUNCATE-guarded; foreign keys only to
  people_page_revisions (RESTRICT) and people_runs (SET NULL).
- people_purge, people_erase and people_retention_overdue are replaced with
  CREATE OR REPLACE and the same signatures, so ownership, the PUBLIC
  revoke and existing EXECUTE grants are untouched; their only change is
  handling the new table. Downgrade restores the previous bodies verbatim.
- No other table, function, trigger or schema changes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '796520d6c692'
down_revision: Union[str, Sequence[str], None] = 'b06e02a4656b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OVERDUE = r'''
CREATE OR REPLACE FUNCTION sourcing.people_retention_overdue()
RETURNS TABLE (row_class text, overdue bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH bounds AS (
        SELECT pg_catalog.clock_timestamp() - interval '90 days' AS cutoff,
               pg_catalog.clock_timestamp() - interval '365 days' AS operational,
               pg_catalog.clock_timestamp() AS now
    )
    SELECT 'affiliation', pg_catalog.count(*) FROM sourcing.person_affiliations a, bounds b
        WHERE a.last_observed_at < b.cutoff
    UNION ALL
    SELECT 'role', pg_catalog.count(*) FROM sourcing.person_roles r, bounds b
        WHERE r.last_observed_at < b.cutoff
    UNION ALL
    SELECT 'channel', pg_catalog.count(*) FROM sourcing.contact_channels c, bounds b
        WHERE c.last_observed_at < b.cutoff
    UNION ALL
    SELECT 'evidence', pg_catalog.count(*) FROM sourcing.people_evidence e
        JOIN sourcing.people_page_revisions rv ON rv.id = e.revision_id, bounds b
        WHERE rv.last_observed_at < b.cutoff
    UNION ALL
    SELECT 'person', pg_catalog.count(*) FROM sourcing.persons p
        WHERE NOT EXISTS (SELECT 1 FROM sourcing.person_affiliations a WHERE a.person_id = p.id)
          AND NOT EXISTS (SELECT 1 FROM sourcing.contact_channels c WHERE c.person_id = p.id)
    UNION ALL
    SELECT 'absence', pg_catalog.count(*) FROM sourcing.person_listing_absences ab
        JOIN sourcing.people_page_revisions rv ON rv.id = ab.revision_id, bounds b
        WHERE rv.last_observed_at < b.cutoff
    UNION ALL
    SELECT 'page_observation', pg_catalog.count(*)
        FROM sourcing.people_page_observations o, bounds b
        WHERE o.observed_at < b.cutoff
    UNION ALL
    SELECT 'page_revision', pg_catalog.count(*) FROM sourcing.people_page_revisions rv, bounds b
        WHERE rv.last_observed_at < b.cutoff
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.people_page_observations o WHERE o.revision_id = rv.id)
          AND NOT EXISTS (SELECT 1 FROM sourcing.people_evidence e WHERE e.revision_id = rv.id)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.person_listing_absences ab WHERE ab.revision_id = rv.id)
    UNION ALL
    SELECT 'page', pg_catalog.count(*) FROM sourcing.people_pages pg, bounds b
        WHERE pg.last_observed_at < b.cutoff
          AND NOT EXISTS (SELECT 1 FROM sourcing.people_page_revisions rv WHERE rv.page_id = pg.id)
    UNION ALL
    SELECT 'attempt', pg_catalog.count(*) FROM sourcing.people_provider_attempts t, bounds b
        WHERE t.recorded_at < b.operational
    UNION ALL
    SELECT 'collection_state', pg_catalog.count(*) FROM sourcing.people_collection_states st, bounds b
        WHERE COALESCE(st.last_attempt_at, st.created_at) < b.operational
          AND (st.lease_expires_at IS NULL OR st.lease_expires_at < b.now)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.people_provider_attempts t
              WHERE t.domain = st.domain AND t.provider = st.provider)
    UNION ALL
    SELECT 'run', pg_catalog.count(*) FROM sourcing.people_runs ru, bounds b
        WHERE ru.created_at < b.operational AND ru.status IN ('completed', 'failed')
$$;
'''

PURGE = r'''
CREATE OR REPLACE FUNCTION sourcing.people_purge(p_limit integer)
RETURNS TABLE (
    evidence_deleted integer,
    roles_deleted integer,
    channels_deleted integer,
    affiliations_deleted integer,
    absences_deleted integer,
    persons_deleted integer,
    revisions_deleted integer,
    pages_deleted integer,
    attempts_deleted integer,
    states_deleted integer,
    runs_deleted integer,
    more_remaining boolean
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    -- PROVISIONAL (D5): mirrors DEFAULT_RETENTION_POLICY; a test holds parity.
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_cutoff timestamptz := v_now - interval '90 days';
    v_operational timestamptz := v_now - interval '365 days';
    v_affiliations uuid[];
    v_roles uuid[];
    v_channels uuid[];
    v_persons uuid[];
    n_evidence integer;
    n_roles integer;
    n_channels integer;
    n_affiliations integer;
    n_absences integer;
    n_persons integer;
    n_revisions integer;
    n_pages integer;
    n_attempts integer;
    n_states integer;
    n_runs integer;
    n_more boolean;
BEGIN
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'people retention: invalid limit' USING ERRCODE = 'PE003';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(7365000108);

    v_affiliations := ARRAY(
        SELECT a.id FROM sourcing.person_affiliations a WHERE a.last_observed_at < v_cutoff
        ORDER BY a.last_observed_at, a.id LIMIT p_limit
    );
    -- Every role of an expired affiliation goes with it (no limit: a
    -- partial role set would block the affiliation's delete), plus expired
    -- roles of live affiliations, bounded.
    v_roles := ARRAY(
        SELECT r.id FROM sourcing.person_roles r WHERE r.affiliation_id = ANY (v_affiliations)
    ) || ARRAY(
        SELECT r.id FROM sourcing.person_roles r
        WHERE r.last_observed_at < v_cutoff AND NOT (r.affiliation_id = ANY (v_affiliations))
        ORDER BY r.last_observed_at, r.id LIMIT p_limit
    );
    v_channels := ARRAY(
        SELECT c.id FROM sourcing.contact_channels c WHERE c.last_observed_at < v_cutoff
        ORDER BY c.last_observed_at, c.id LIMIT p_limit
    );

    -- Evidence goes with its target, and on its own once the revision it
    -- cites is past retention (a live target always has fresher evidence).
    DELETE FROM sourcing.people_evidence e
    WHERE e.affiliation_id = ANY (v_affiliations) OR e.role_id = ANY (v_roles)
       OR e.channel_id = ANY (v_channels)
       OR e.id IN (
           SELECT e2.id FROM sourcing.people_evidence e2
           JOIN sourcing.people_page_revisions rv ON rv.id = e2.revision_id
           WHERE rv.last_observed_at < v_cutoff
           ORDER BY rv.last_observed_at, e2.id LIMIT p_limit);
    GET DIAGNOSTICS n_evidence = ROW_COUNT;
    DELETE FROM sourcing.person_roles r WHERE r.id = ANY (v_roles);
    GET DIAGNOSTICS n_roles = ROW_COUNT;
    DELETE FROM sourcing.contact_channels c WHERE c.id = ANY (v_channels);
    GET DIAGNOSTICS n_channels = ROW_COUNT;
    DELETE FROM sourcing.person_affiliations a WHERE a.id = ANY (v_affiliations);
    GET DIAGNOSTICS n_affiliations = ROW_COUNT;

    v_persons := ARRAY(
        SELECT p.id FROM sourcing.persons p
        WHERE NOT EXISTS (SELECT 1 FROM sourcing.person_affiliations a WHERE a.person_id = p.id)
          AND NOT EXISTS (SELECT 1 FROM sourcing.contact_channels c WHERE c.person_id = p.id)
        ORDER BY p.last_observed_at, p.id LIMIT p_limit
    );
    DELETE FROM sourcing.person_listing_absences ab
    WHERE ab.person_id = ANY (v_persons)
       OR ab.id IN (
           SELECT ab2.id FROM sourcing.person_listing_absences ab2
           JOIN sourcing.people_page_revisions rv ON rv.id = ab2.revision_id
           WHERE rv.last_observed_at < v_cutoff
           ORDER BY rv.last_observed_at, ab2.id LIMIT p_limit);
    GET DIAGNOSTICS n_absences = ROW_COUNT;
    DELETE FROM sourcing.persons p WHERE p.id = ANY (v_persons);
    GET DIAGNOSTICS n_persons = ROW_COUNT;

    -- D20: qualifying observations past retention (overdue() counts them).
    DELETE FROM sourcing.people_page_observations o
    WHERE o.id IN (
        SELECT o2.id FROM sourcing.people_page_observations o2
        WHERE o2.observed_at < v_cutoff
        ORDER BY o2.observed_at, o2.id LIMIT p_limit);

    DELETE FROM sourcing.people_page_revisions rv
    WHERE rv.id IN (
        SELECT rv2.id FROM sourcing.people_page_revisions rv2
        WHERE rv2.last_observed_at < v_cutoff
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.people_page_observations o WHERE o.revision_id = rv2.id)
          AND NOT EXISTS (SELECT 1 FROM sourcing.people_evidence e WHERE e.revision_id = rv2.id)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.person_listing_absences ab WHERE ab.revision_id = rv2.id)
        ORDER BY rv2.last_observed_at, rv2.id LIMIT p_limit);
    GET DIAGNOSTICS n_revisions = ROW_COUNT;
    DELETE FROM sourcing.people_pages pg
    WHERE pg.id IN (
        SELECT pg2.id FROM sourcing.people_pages pg2
        WHERE pg2.last_observed_at < v_cutoff
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.people_page_revisions rv WHERE rv.page_id = pg2.id)
        ORDER BY pg2.last_observed_at, pg2.id LIMIT p_limit);
    GET DIAGNOSTICS n_pages = ROW_COUNT;

    DELETE FROM sourcing.people_provider_attempts t
    WHERE t.id IN (
        SELECT t2.id FROM sourcing.people_provider_attempts t2
        WHERE t2.recorded_at < v_operational ORDER BY t2.recorded_at, t2.id LIMIT p_limit);
    GET DIAGNOSTICS n_attempts = ROW_COUNT;
    DELETE FROM sourcing.people_collection_states st
    WHERE (st.domain, st.provider) IN (
        SELECT st2.domain, st2.provider FROM sourcing.people_collection_states st2
        WHERE COALESCE(st2.last_attempt_at, st2.created_at) < v_operational
          AND (st2.lease_expires_at IS NULL OR st2.lease_expires_at < v_now)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.people_provider_attempts t
              WHERE t.domain = st2.domain AND t.provider = st2.provider)
        ORDER BY st2.domain, st2.provider LIMIT p_limit);
    GET DIAGNOSTICS n_states = ROW_COUNT;
    DELETE FROM sourcing.people_runs ru
    WHERE ru.id IN (
        SELECT ru2.id FROM sourcing.people_runs ru2
        WHERE ru2.created_at < v_operational AND ru2.status IN ('completed', 'failed')
        ORDER BY ru2.created_at, ru2.id LIMIT p_limit);
    GET DIAGNOSTICS n_runs = ROW_COUNT;

    SELECT EXISTS (
        SELECT 1 FROM sourcing.people_retention_overdue() o
        WHERE o.overdue > 0
    ) INTO n_more;

    RETURN QUERY SELECT n_evidence, n_roles, n_channels, n_affiliations, n_absences, n_persons,
        n_revisions, n_pages, n_attempts, n_states, n_runs, n_more;
END;
$$;
'''

ERASE = r'''
CREATE OR REPLACE FUNCTION sourcing.people_erase(
    p_request_id uuid,
    p_origin text,
    p_kinds text[],
    p_domains text[],
    p_values text[],
    p_hmacs text[],
    p_versions integer[],
    p_subjects uuid[],
    p_derived boolean[]
)
RETURNS TABLE (
    persons_deleted integer,
    affiliations_deleted integer,
    roles_deleted integer,
    channels_deleted integer,
    evidence_deleted integer,
    absences_deleted integer,
    revisions_deleted integer,
    pages_deleted integer,
    suppressions_added integer,
    replayed boolean
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    v_request sourcing.people_erasure_requests%ROWTYPE;
    v_fingerprint text;
    v_domains text[];
    v_direct uuid[];
    v_persons uuid[];
    v_affiliations uuid[];
    v_roles uuid[];
    v_channels uuid[];
    v_revisions uuid[];
    v_pages uuid[];
    n_persons integer;
    n_affiliations integer;
    n_roles integer;
    n_channels integer;
    n_evidence integer;
    n_absences integer;
    n_revisions integer;
    n_pages integer;
    n_suppressions integer;
BEGIN
    PERFORM sourcing.people_check_identifiers(p_kinds, p_domains, p_values);
    IF p_origin IS NULL OR p_origin NOT IN ('opt_out', 'erasure_request', 'domain_opt_out')
       OR p_hmacs IS NULL OR p_versions IS NULL OR p_subjects IS NULL OR p_derived IS NULL
       OR pg_catalog.cardinality(p_hmacs) <> pg_catalog.cardinality(p_kinds)
       OR pg_catalog.cardinality(p_versions) <> pg_catalog.cardinality(p_kinds)
       OR pg_catalog.cardinality(p_subjects) <> pg_catalog.cardinality(p_kinds)
       OR pg_catalog.cardinality(p_derived) <> pg_catalog.cardinality(p_kinds)
       OR EXISTS (
           SELECT 1
           FROM unnest(p_kinds, p_hmacs, p_versions, p_subjects, p_derived)
                AS u(k, h, v, s, d)
           WHERE d IS NULL
              OR (k = 'domain' AND (h IS NOT NULL OR v IS NOT NULL OR d))
              OR (k <> 'domain' AND (h IS NULL OR h !~ '^[0-9a-f]{64}$'
                                     OR v IS NULL OR v <= 0 OR s IS NULL))
       ) THEN
        RAISE EXCEPTION 'people erasure: invalid keys' USING ERRCODE = 'PE003';
    END IF;

    -- Serializes with every people batch (shared lock) and with retention.
    PERFORM pg_catalog.pg_advisory_xact_lock(7365000108);

    SELECT * INTO v_request FROM sourcing.people_erasure_requests r
    WHERE r.id = p_request_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'people erasure: unknown request' USING ERRCODE = 'PE004';
    END IF;

    -- The request's own keys (never derived ones, never plaintext personal
    -- values): HMACs, plus the plaintext company domain for domain kind.
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
               COALESCE(pg_catalog.string_agg(u.k || ':' || COALESCE(u.h, u.val), ','
                        ORDER BY u.k, COALESCE(u.h, u.val)), ''), 'UTF8')), 'hex')
    INTO v_fingerprint
    FROM unnest(p_kinds, p_values, p_hmacs, p_derived) AS u(k, val, h, d)
    WHERE NOT u.d;

    IF v_request.status = 'completed' THEN
        IF v_request.fingerprint = v_fingerprint THEN
            RETURN QUERY SELECT v_request.persons_deleted, v_request.affiliations_deleted,
                v_request.roles_deleted, v_request.channels_deleted, v_request.evidence_deleted,
                v_request.absences_deleted, v_request.revisions_deleted, v_request.pages_deleted,
                v_request.suppressions_added, true;
            RETURN;
        END IF;
        RAISE EXCEPTION 'people erasure: request conflict' USING ERRCODE = 'PE001';
    END IF;

    v_domains := ARRAY(
        SELECT u.val FROM unnest(p_kinds, p_values) AS u(k, val) WHERE u.k = 'domain'
    );
    v_direct := ARRAY(SELECT p.id FROM sourcing.persons p WHERE 
    EXISTS (
        SELECT 1 FROM unnest(p_kinds, p_domains, p_values) AS s(k, dom, val)
        WHERE (s.k = 'person' AND p.domain = s.dom AND p.name_key = s.val)
           OR (s.k = 'person_any_domain' AND p.name_key = s.val)
           OR (s.k IN ('email', 'profile') AND EXISTS (
                   SELECT 1 FROM sourcing.contact_channels c
                   WHERE c.person_id = p.id
                     AND c.kind = CASE s.k WHEN 'email' THEN 'email' ELSE 'profile_link' END
                     AND c.value_key = s.val))
    ));

    -- Every identifier of a directly matched person must be suppressed too,
    -- so they cannot come back by another path. A channel added since the
    -- caller's preview fails the whole call; the caller previews again.
    IF EXISTS (
        SELECT 1 FROM (
            SELECT 'person'::text AS k, p.domain AS dom, p.name_key AS val
            FROM sourcing.persons p WHERE p.id = ANY (v_direct)
            UNION ALL
            SELECT CASE c.kind WHEN 'email' THEN 'email' ELSE 'profile' END, NULL::text, c.value_key
            FROM sourcing.contact_channels c WHERE c.person_id = ANY (v_direct)
        ) AS required
        WHERE NOT EXISTS (
            SELECT 1 FROM unnest(p_kinds, p_domains, p_values) AS s(k, dom, val)
            WHERE s.k = required.k AND s.dom IS NOT DISTINCT FROM required.dom
              AND s.val = required.val
        )
    ) THEN
        RAISE EXCEPTION 'people erasure: derived keys missing' USING ERRCODE = 'PE002';
    END IF;

    v_persons := v_direct || ARRAY(
        SELECT p.id FROM sourcing.persons p WHERE p.domain = ANY (v_domains)
    );
    v_affiliations := ARRAY(
        SELECT a.id FROM sourcing.person_affiliations a WHERE a.person_id = ANY (v_persons)
    );
    v_roles := ARRAY(
        SELECT r.id FROM sourcing.person_roles r WHERE r.affiliation_id = ANY (v_affiliations)
    );
    v_channels := ARRAY(
        SELECT c.id FROM sourcing.contact_channels c
        WHERE c.person_id = ANY (v_persons)
           OR c.domain = ANY (v_domains)
           OR (c.subject = 'company' AND c.kind = 'email' AND c.value_key IN (
                   SELECT u.val FROM unnest(p_kinds, p_values) AS u(k, val)
                   WHERE u.k = 'email'))
    );
    v_revisions := ARRAY(
        SELECT e.revision_id FROM sourcing.people_evidence e
        WHERE e.affiliation_id = ANY (v_affiliations) OR e.role_id = ANY (v_roles)
           OR e.channel_id = ANY (v_channels)
        UNION
        SELECT ab.revision_id FROM sourcing.person_listing_absences ab
        WHERE ab.person_id = ANY (v_persons)
        UNION
        SELECT rv.id FROM sourcing.people_page_revisions rv
        JOIN sourcing.people_pages pg ON pg.id = rv.page_id
        WHERE pg.domain = ANY (v_domains)
    );

    -- Child first: every foreign key stays enforced.
    DELETE FROM sourcing.people_evidence e
    WHERE e.affiliation_id = ANY (v_affiliations) OR e.role_id = ANY (v_roles)
       OR e.channel_id = ANY (v_channels);
    GET DIAGNOSTICS n_evidence = ROW_COUNT;
    DELETE FROM sourcing.person_listing_absences ab WHERE ab.person_id = ANY (v_persons);
    GET DIAGNOSTICS n_absences = ROW_COUNT;
    DELETE FROM sourcing.person_roles r WHERE r.id = ANY (v_roles);
    GET DIAGNOSTICS n_roles = ROW_COUNT;
    DELETE FROM sourcing.contact_channels c WHERE c.id = ANY (v_channels);
    GET DIAGNOSTICS n_channels = ROW_COUNT;
    DELETE FROM sourcing.person_affiliations a WHERE a.id = ANY (v_affiliations);
    GET DIAGNOSTICS n_affiliations = ROW_COUNT;
    DELETE FROM sourcing.persons p WHERE p.id = ANY (v_persons);
    GET DIAGNOSTICS n_persons = ROW_COUNT;

    -- D20: the qualifying-scan evidence of every revision this erasure
    -- removes (one no evidence or absence row still needs).
    DELETE FROM sourcing.people_page_observations o
    WHERE o.revision_id = ANY (v_revisions)
      AND NOT EXISTS (SELECT 1 FROM sourcing.people_evidence e WHERE e.revision_id = o.revision_id)
      AND NOT EXISTS (
          SELECT 1 FROM sourcing.person_listing_absences ab WHERE ab.revision_id = o.revision_id);

    WITH gone AS (
        DELETE FROM sourcing.people_page_revisions rv
        WHERE rv.id = ANY (v_revisions)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.people_page_observations o WHERE o.revision_id = rv.id)
          AND NOT EXISTS (SELECT 1 FROM sourcing.people_evidence e WHERE e.revision_id = rv.id)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.person_listing_absences ab WHERE ab.revision_id = rv.id)
        RETURNING rv.page_id
    )
    SELECT pg_catalog.count(*)::integer, ARRAY(SELECT DISTINCT g.page_id FROM gone g)
    INTO n_revisions, v_pages FROM gone;

    DELETE FROM sourcing.people_pages pg
    WHERE (pg.id = ANY (v_pages) OR pg.domain = ANY (v_domains))
      AND NOT EXISTS (SELECT 1 FROM sourcing.people_page_revisions rv WHERE rv.page_id = pg.id);
    GET DIAGNOSTICS n_pages = ROW_COUNT;

    WITH added AS (
        INSERT INTO sourcing.people_suppressions
            (kind, key_hmac, key_version, domain, subject_id, origin, erasure_request_id)
        SELECT u.k, u.h, u.v,
               CASE WHEN u.k = 'domain' THEN u.val END,
               CASE WHEN u.k = 'domain' THEN NULL ELSE u.s END,
               p_origin, p_request_id
        FROM unnest(p_kinds, p_values, p_hmacs, p_versions, p_subjects)
             AS u(k, val, h, v, s)
        ON CONFLICT DO NOTHING
        RETURNING 1
    )
    SELECT pg_catalog.count(*)::integer INTO n_suppressions FROM added;

    UPDATE sourcing.people_erasure_requests r SET
        status = 'completed',
        completed_at = pg_catalog.clock_timestamp(),
        executed_by = session_user,
        fingerprint = v_fingerprint,
        persons_deleted = n_persons,
        affiliations_deleted = n_affiliations,
        roles_deleted = n_roles,
        channels_deleted = n_channels,
        evidence_deleted = n_evidence,
        absences_deleted = n_absences,
        revisions_deleted = n_revisions,
        pages_deleted = n_pages,
        suppressions_added = n_suppressions
    WHERE r.id = p_request_id;

    RETURN QUERY SELECT n_persons, n_affiliations, n_roles, n_channels, n_evidence, n_absences,
        n_revisions, n_pages, n_suppressions, false;
END;
$$;
'''

PREVIOUS_OVERDUE = r'''
CREATE OR REPLACE FUNCTION sourcing.people_retention_overdue()
RETURNS TABLE (row_class text, overdue bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH bounds AS (
        SELECT pg_catalog.clock_timestamp() - interval '90 days' AS cutoff,
               pg_catalog.clock_timestamp() - interval '365 days' AS operational,
               pg_catalog.clock_timestamp() AS now
    )
    SELECT 'affiliation', pg_catalog.count(*) FROM sourcing.person_affiliations a, bounds b
        WHERE a.last_observed_at < b.cutoff
    UNION ALL
    SELECT 'role', pg_catalog.count(*) FROM sourcing.person_roles r, bounds b
        WHERE r.last_observed_at < b.cutoff
    UNION ALL
    SELECT 'channel', pg_catalog.count(*) FROM sourcing.contact_channels c, bounds b
        WHERE c.last_observed_at < b.cutoff
    UNION ALL
    SELECT 'evidence', pg_catalog.count(*) FROM sourcing.people_evidence e
        JOIN sourcing.people_page_revisions rv ON rv.id = e.revision_id, bounds b
        WHERE rv.last_observed_at < b.cutoff
    UNION ALL
    SELECT 'person', pg_catalog.count(*) FROM sourcing.persons p
        WHERE NOT EXISTS (SELECT 1 FROM sourcing.person_affiliations a WHERE a.person_id = p.id)
          AND NOT EXISTS (SELECT 1 FROM sourcing.contact_channels c WHERE c.person_id = p.id)
    UNION ALL
    SELECT 'absence', pg_catalog.count(*) FROM sourcing.person_listing_absences ab
        JOIN sourcing.people_page_revisions rv ON rv.id = ab.revision_id, bounds b
        WHERE rv.last_observed_at < b.cutoff
    UNION ALL
    SELECT 'page_revision', pg_catalog.count(*) FROM sourcing.people_page_revisions rv, bounds b
        WHERE rv.last_observed_at < b.cutoff
          AND NOT EXISTS (SELECT 1 FROM sourcing.people_evidence e WHERE e.revision_id = rv.id)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.person_listing_absences ab WHERE ab.revision_id = rv.id)
    UNION ALL
    SELECT 'page', pg_catalog.count(*) FROM sourcing.people_pages pg, bounds b
        WHERE pg.last_observed_at < b.cutoff
          AND NOT EXISTS (SELECT 1 FROM sourcing.people_page_revisions rv WHERE rv.page_id = pg.id)
    UNION ALL
    SELECT 'attempt', pg_catalog.count(*) FROM sourcing.people_provider_attempts t, bounds b
        WHERE t.recorded_at < b.operational
    UNION ALL
    SELECT 'collection_state', pg_catalog.count(*) FROM sourcing.people_collection_states st, bounds b
        WHERE COALESCE(st.last_attempt_at, st.created_at) < b.operational
          AND (st.lease_expires_at IS NULL OR st.lease_expires_at < b.now)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.people_provider_attempts t
              WHERE t.domain = st.domain AND t.provider = st.provider)
    UNION ALL
    SELECT 'run', pg_catalog.count(*) FROM sourcing.people_runs ru, bounds b
        WHERE ru.created_at < b.operational AND ru.status IN ('completed', 'failed')
$$;
'''

PREVIOUS_PURGE = r'''
CREATE OR REPLACE FUNCTION sourcing.people_purge(p_limit integer)
RETURNS TABLE (
    evidence_deleted integer,
    roles_deleted integer,
    channels_deleted integer,
    affiliations_deleted integer,
    absences_deleted integer,
    persons_deleted integer,
    revisions_deleted integer,
    pages_deleted integer,
    attempts_deleted integer,
    states_deleted integer,
    runs_deleted integer,
    more_remaining boolean
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    -- PROVISIONAL (D5): mirrors DEFAULT_RETENTION_POLICY; a test holds parity.
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_cutoff timestamptz := v_now - interval '90 days';
    v_operational timestamptz := v_now - interval '365 days';
    v_affiliations uuid[];
    v_roles uuid[];
    v_channels uuid[];
    v_persons uuid[];
    n_evidence integer;
    n_roles integer;
    n_channels integer;
    n_affiliations integer;
    n_absences integer;
    n_persons integer;
    n_revisions integer;
    n_pages integer;
    n_attempts integer;
    n_states integer;
    n_runs integer;
    n_more boolean;
BEGIN
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'people retention: invalid limit' USING ERRCODE = 'PE003';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(7365000108);

    v_affiliations := ARRAY(
        SELECT a.id FROM sourcing.person_affiliations a WHERE a.last_observed_at < v_cutoff
        ORDER BY a.last_observed_at, a.id LIMIT p_limit
    );
    -- Every role of an expired affiliation goes with it (no limit: a
    -- partial role set would block the affiliation's delete), plus expired
    -- roles of live affiliations, bounded.
    v_roles := ARRAY(
        SELECT r.id FROM sourcing.person_roles r WHERE r.affiliation_id = ANY (v_affiliations)
    ) || ARRAY(
        SELECT r.id FROM sourcing.person_roles r
        WHERE r.last_observed_at < v_cutoff AND NOT (r.affiliation_id = ANY (v_affiliations))
        ORDER BY r.last_observed_at, r.id LIMIT p_limit
    );
    v_channels := ARRAY(
        SELECT c.id FROM sourcing.contact_channels c WHERE c.last_observed_at < v_cutoff
        ORDER BY c.last_observed_at, c.id LIMIT p_limit
    );

    -- Evidence goes with its target, and on its own once the revision it
    -- cites is past retention (a live target always has fresher evidence).
    DELETE FROM sourcing.people_evidence e
    WHERE e.affiliation_id = ANY (v_affiliations) OR e.role_id = ANY (v_roles)
       OR e.channel_id = ANY (v_channels)
       OR e.id IN (
           SELECT e2.id FROM sourcing.people_evidence e2
           JOIN sourcing.people_page_revisions rv ON rv.id = e2.revision_id
           WHERE rv.last_observed_at < v_cutoff
           ORDER BY rv.last_observed_at, e2.id LIMIT p_limit);
    GET DIAGNOSTICS n_evidence = ROW_COUNT;
    DELETE FROM sourcing.person_roles r WHERE r.id = ANY (v_roles);
    GET DIAGNOSTICS n_roles = ROW_COUNT;
    DELETE FROM sourcing.contact_channels c WHERE c.id = ANY (v_channels);
    GET DIAGNOSTICS n_channels = ROW_COUNT;
    DELETE FROM sourcing.person_affiliations a WHERE a.id = ANY (v_affiliations);
    GET DIAGNOSTICS n_affiliations = ROW_COUNT;

    v_persons := ARRAY(
        SELECT p.id FROM sourcing.persons p
        WHERE NOT EXISTS (SELECT 1 FROM sourcing.person_affiliations a WHERE a.person_id = p.id)
          AND NOT EXISTS (SELECT 1 FROM sourcing.contact_channels c WHERE c.person_id = p.id)
        ORDER BY p.last_observed_at, p.id LIMIT p_limit
    );
    DELETE FROM sourcing.person_listing_absences ab
    WHERE ab.person_id = ANY (v_persons)
       OR ab.id IN (
           SELECT ab2.id FROM sourcing.person_listing_absences ab2
           JOIN sourcing.people_page_revisions rv ON rv.id = ab2.revision_id
           WHERE rv.last_observed_at < v_cutoff
           ORDER BY rv.last_observed_at, ab2.id LIMIT p_limit);
    GET DIAGNOSTICS n_absences = ROW_COUNT;
    DELETE FROM sourcing.persons p WHERE p.id = ANY (v_persons);
    GET DIAGNOSTICS n_persons = ROW_COUNT;

    DELETE FROM sourcing.people_page_revisions rv
    WHERE rv.id IN (
        SELECT rv2.id FROM sourcing.people_page_revisions rv2
        WHERE rv2.last_observed_at < v_cutoff
          AND NOT EXISTS (SELECT 1 FROM sourcing.people_evidence e WHERE e.revision_id = rv2.id)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.person_listing_absences ab WHERE ab.revision_id = rv2.id)
        ORDER BY rv2.last_observed_at, rv2.id LIMIT p_limit);
    GET DIAGNOSTICS n_revisions = ROW_COUNT;
    DELETE FROM sourcing.people_pages pg
    WHERE pg.id IN (
        SELECT pg2.id FROM sourcing.people_pages pg2
        WHERE pg2.last_observed_at < v_cutoff
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.people_page_revisions rv WHERE rv.page_id = pg2.id)
        ORDER BY pg2.last_observed_at, pg2.id LIMIT p_limit);
    GET DIAGNOSTICS n_pages = ROW_COUNT;

    DELETE FROM sourcing.people_provider_attempts t
    WHERE t.id IN (
        SELECT t2.id FROM sourcing.people_provider_attempts t2
        WHERE t2.recorded_at < v_operational ORDER BY t2.recorded_at, t2.id LIMIT p_limit);
    GET DIAGNOSTICS n_attempts = ROW_COUNT;
    DELETE FROM sourcing.people_collection_states st
    WHERE (st.domain, st.provider) IN (
        SELECT st2.domain, st2.provider FROM sourcing.people_collection_states st2
        WHERE COALESCE(st2.last_attempt_at, st2.created_at) < v_operational
          AND (st2.lease_expires_at IS NULL OR st2.lease_expires_at < v_now)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.people_provider_attempts t
              WHERE t.domain = st2.domain AND t.provider = st2.provider)
        ORDER BY st2.domain, st2.provider LIMIT p_limit);
    GET DIAGNOSTICS n_states = ROW_COUNT;
    DELETE FROM sourcing.people_runs ru
    WHERE ru.id IN (
        SELECT ru2.id FROM sourcing.people_runs ru2
        WHERE ru2.created_at < v_operational AND ru2.status IN ('completed', 'failed')
        ORDER BY ru2.created_at, ru2.id LIMIT p_limit);
    GET DIAGNOSTICS n_runs = ROW_COUNT;

    SELECT EXISTS (
        SELECT 1 FROM sourcing.people_retention_overdue() o
        WHERE o.overdue > 0
    ) INTO n_more;

    RETURN QUERY SELECT n_evidence, n_roles, n_channels, n_affiliations, n_absences, n_persons,
        n_revisions, n_pages, n_attempts, n_states, n_runs, n_more;
END;
$$;
'''

PREVIOUS_ERASE = r'''
CREATE OR REPLACE FUNCTION sourcing.people_erase(
    p_request_id uuid,
    p_origin text,
    p_kinds text[],
    p_domains text[],
    p_values text[],
    p_hmacs text[],
    p_versions integer[],
    p_subjects uuid[],
    p_derived boolean[]
)
RETURNS TABLE (
    persons_deleted integer,
    affiliations_deleted integer,
    roles_deleted integer,
    channels_deleted integer,
    evidence_deleted integer,
    absences_deleted integer,
    revisions_deleted integer,
    pages_deleted integer,
    suppressions_added integer,
    replayed boolean
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    v_request sourcing.people_erasure_requests%ROWTYPE;
    v_fingerprint text;
    v_domains text[];
    v_direct uuid[];
    v_persons uuid[];
    v_affiliations uuid[];
    v_roles uuid[];
    v_channels uuid[];
    v_revisions uuid[];
    v_pages uuid[];
    n_persons integer;
    n_affiliations integer;
    n_roles integer;
    n_channels integer;
    n_evidence integer;
    n_absences integer;
    n_revisions integer;
    n_pages integer;
    n_suppressions integer;
BEGIN
    PERFORM sourcing.people_check_identifiers(p_kinds, p_domains, p_values);
    IF p_origin IS NULL OR p_origin NOT IN ('opt_out', 'erasure_request', 'domain_opt_out')
       OR p_hmacs IS NULL OR p_versions IS NULL OR p_subjects IS NULL OR p_derived IS NULL
       OR pg_catalog.cardinality(p_hmacs) <> pg_catalog.cardinality(p_kinds)
       OR pg_catalog.cardinality(p_versions) <> pg_catalog.cardinality(p_kinds)
       OR pg_catalog.cardinality(p_subjects) <> pg_catalog.cardinality(p_kinds)
       OR pg_catalog.cardinality(p_derived) <> pg_catalog.cardinality(p_kinds)
       OR EXISTS (
           SELECT 1
           FROM unnest(p_kinds, p_hmacs, p_versions, p_subjects, p_derived)
                AS u(k, h, v, s, d)
           WHERE d IS NULL
              OR (k = 'domain' AND (h IS NOT NULL OR v IS NOT NULL OR d))
              OR (k <> 'domain' AND (h IS NULL OR h !~ '^[0-9a-f]{64}$'
                                     OR v IS NULL OR v <= 0 OR s IS NULL))
       ) THEN
        RAISE EXCEPTION 'people erasure: invalid keys' USING ERRCODE = 'PE003';
    END IF;

    -- Serializes with every people batch (shared lock) and with retention.
    PERFORM pg_catalog.pg_advisory_xact_lock(7365000108);

    SELECT * INTO v_request FROM sourcing.people_erasure_requests r
    WHERE r.id = p_request_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'people erasure: unknown request' USING ERRCODE = 'PE004';
    END IF;

    -- The request's own keys (never derived ones, never plaintext personal
    -- values): HMACs, plus the plaintext company domain for domain kind.
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
               COALESCE(pg_catalog.string_agg(u.k || ':' || COALESCE(u.h, u.val), ','
                        ORDER BY u.k, COALESCE(u.h, u.val)), ''), 'UTF8')), 'hex')
    INTO v_fingerprint
    FROM unnest(p_kinds, p_values, p_hmacs, p_derived) AS u(k, val, h, d)
    WHERE NOT u.d;

    IF v_request.status = 'completed' THEN
        IF v_request.fingerprint = v_fingerprint THEN
            RETURN QUERY SELECT v_request.persons_deleted, v_request.affiliations_deleted,
                v_request.roles_deleted, v_request.channels_deleted, v_request.evidence_deleted,
                v_request.absences_deleted, v_request.revisions_deleted, v_request.pages_deleted,
                v_request.suppressions_added, true;
            RETURN;
        END IF;
        RAISE EXCEPTION 'people erasure: request conflict' USING ERRCODE = 'PE001';
    END IF;

    v_domains := ARRAY(
        SELECT u.val FROM unnest(p_kinds, p_values) AS u(k, val) WHERE u.k = 'domain'
    );
    v_direct := ARRAY(SELECT p.id FROM sourcing.persons p WHERE 
    EXISTS (
        SELECT 1 FROM unnest(p_kinds, p_domains, p_values) AS s(k, dom, val)
        WHERE (s.k = 'person' AND p.domain = s.dom AND p.name_key = s.val)
           OR (s.k = 'person_any_domain' AND p.name_key = s.val)
           OR (s.k IN ('email', 'profile') AND EXISTS (
                   SELECT 1 FROM sourcing.contact_channels c
                   WHERE c.person_id = p.id
                     AND c.kind = CASE s.k WHEN 'email' THEN 'email' ELSE 'profile_link' END
                     AND c.value_key = s.val))
    ));

    -- Every identifier of a directly matched person must be suppressed too,
    -- so they cannot come back by another path. A channel added since the
    -- caller's preview fails the whole call; the caller previews again.
    IF EXISTS (
        SELECT 1 FROM (
            SELECT 'person'::text AS k, p.domain AS dom, p.name_key AS val
            FROM sourcing.persons p WHERE p.id = ANY (v_direct)
            UNION ALL
            SELECT CASE c.kind WHEN 'email' THEN 'email' ELSE 'profile' END, NULL::text, c.value_key
            FROM sourcing.contact_channels c WHERE c.person_id = ANY (v_direct)
        ) AS required
        WHERE NOT EXISTS (
            SELECT 1 FROM unnest(p_kinds, p_domains, p_values) AS s(k, dom, val)
            WHERE s.k = required.k AND s.dom IS NOT DISTINCT FROM required.dom
              AND s.val = required.val
        )
    ) THEN
        RAISE EXCEPTION 'people erasure: derived keys missing' USING ERRCODE = 'PE002';
    END IF;

    v_persons := v_direct || ARRAY(
        SELECT p.id FROM sourcing.persons p WHERE p.domain = ANY (v_domains)
    );
    v_affiliations := ARRAY(
        SELECT a.id FROM sourcing.person_affiliations a WHERE a.person_id = ANY (v_persons)
    );
    v_roles := ARRAY(
        SELECT r.id FROM sourcing.person_roles r WHERE r.affiliation_id = ANY (v_affiliations)
    );
    v_channels := ARRAY(
        SELECT c.id FROM sourcing.contact_channels c
        WHERE c.person_id = ANY (v_persons)
           OR c.domain = ANY (v_domains)
           OR (c.subject = 'company' AND c.kind = 'email' AND c.value_key IN (
                   SELECT u.val FROM unnest(p_kinds, p_values) AS u(k, val)
                   WHERE u.k = 'email'))
    );
    v_revisions := ARRAY(
        SELECT e.revision_id FROM sourcing.people_evidence e
        WHERE e.affiliation_id = ANY (v_affiliations) OR e.role_id = ANY (v_roles)
           OR e.channel_id = ANY (v_channels)
        UNION
        SELECT ab.revision_id FROM sourcing.person_listing_absences ab
        WHERE ab.person_id = ANY (v_persons)
        UNION
        SELECT rv.id FROM sourcing.people_page_revisions rv
        JOIN sourcing.people_pages pg ON pg.id = rv.page_id
        WHERE pg.domain = ANY (v_domains)
    );

    -- Child first: every foreign key stays enforced.
    DELETE FROM sourcing.people_evidence e
    WHERE e.affiliation_id = ANY (v_affiliations) OR e.role_id = ANY (v_roles)
       OR e.channel_id = ANY (v_channels);
    GET DIAGNOSTICS n_evidence = ROW_COUNT;
    DELETE FROM sourcing.person_listing_absences ab WHERE ab.person_id = ANY (v_persons);
    GET DIAGNOSTICS n_absences = ROW_COUNT;
    DELETE FROM sourcing.person_roles r WHERE r.id = ANY (v_roles);
    GET DIAGNOSTICS n_roles = ROW_COUNT;
    DELETE FROM sourcing.contact_channels c WHERE c.id = ANY (v_channels);
    GET DIAGNOSTICS n_channels = ROW_COUNT;
    DELETE FROM sourcing.person_affiliations a WHERE a.id = ANY (v_affiliations);
    GET DIAGNOSTICS n_affiliations = ROW_COUNT;
    DELETE FROM sourcing.persons p WHERE p.id = ANY (v_persons);
    GET DIAGNOSTICS n_persons = ROW_COUNT;

    WITH gone AS (
        DELETE FROM sourcing.people_page_revisions rv
        WHERE rv.id = ANY (v_revisions)
          AND NOT EXISTS (SELECT 1 FROM sourcing.people_evidence e WHERE e.revision_id = rv.id)
          AND NOT EXISTS (
              SELECT 1 FROM sourcing.person_listing_absences ab WHERE ab.revision_id = rv.id)
        RETURNING rv.page_id
    )
    SELECT pg_catalog.count(*)::integer, ARRAY(SELECT DISTINCT g.page_id FROM gone g)
    INTO n_revisions, v_pages FROM gone;

    DELETE FROM sourcing.people_pages pg
    WHERE (pg.id = ANY (v_pages) OR pg.domain = ANY (v_domains))
      AND NOT EXISTS (SELECT 1 FROM sourcing.people_page_revisions rv WHERE rv.page_id = pg.id);
    GET DIAGNOSTICS n_pages = ROW_COUNT;

    WITH added AS (
        INSERT INTO sourcing.people_suppressions
            (kind, key_hmac, key_version, domain, subject_id, origin, erasure_request_id)
        SELECT u.k, u.h, u.v,
               CASE WHEN u.k = 'domain' THEN u.val END,
               CASE WHEN u.k = 'domain' THEN NULL ELSE u.s END,
               p_origin, p_request_id
        FROM unnest(p_kinds, p_values, p_hmacs, p_versions, p_subjects)
             AS u(k, val, h, v, s)
        ON CONFLICT DO NOTHING
        RETURNING 1
    )
    SELECT pg_catalog.count(*)::integer INTO n_suppressions FROM added;

    UPDATE sourcing.people_erasure_requests r SET
        status = 'completed',
        completed_at = pg_catalog.clock_timestamp(),
        executed_by = session_user,
        fingerprint = v_fingerprint,
        persons_deleted = n_persons,
        affiliations_deleted = n_affiliations,
        roles_deleted = n_roles,
        channels_deleted = n_channels,
        evidence_deleted = n_evidence,
        absences_deleted = n_absences,
        revisions_deleted = n_revisions,
        pages_deleted = n_pages,
        suppressions_added = n_suppressions
    WHERE r.id = p_request_id;

    RETURN QUERY SELECT n_persons, n_affiliations, n_roles, n_channels, n_evidence, n_absences,
        n_revisions, n_pages, n_suppressions, false;
END;
$$;
'''


def upgrade() -> None:
    """Upgrade schema."""
    # ### commands auto generated by Alembic - please adjust! ###
    op.create_table('people_page_observations',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('revision_id', sa.UUID(), nullable=False),
    sa.Column('people_run_id', sa.UUID(), nullable=True),
    sa.Column('lease_epoch', sa.BigInteger(), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('extractor_version', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('char_length(extractor_version) BETWEEN 1 AND 16', name='people_page_observations_extractor_version_check'),
    sa.CheckConstraint('lease_epoch >= 1', name='people_page_observations_epoch_check'),
    sa.ForeignKeyConstraint(['people_run_id'], ['sourcing.people_runs.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['revision_id'], ['sourcing.people_page_revisions.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('people_page_observations_chronology_idx', 'people_page_observations', ['revision_id', 'observed_at'], unique=False, schema='sourcing')
    op.create_index('people_page_observations_observed_idx', 'people_page_observations', ['observed_at'], unique=False, schema='sourcing')
    op.create_index('people_page_observations_run_idx', 'people_page_observations', ['people_run_id'], unique=False, schema='sourcing')
    op.create_index('people_page_observations_scan_key', 'people_page_observations', ['revision_id', 'people_run_id', 'lease_epoch'], unique=True, schema='sourcing')
    # ### end Alembic commands ###
    op.execute(
        "CREATE TRIGGER people_page_observations_row_guard BEFORE UPDATE OR DELETE "
        "ON sourcing.people_page_observations FOR EACH ROW "
        "EXECUTE FUNCTION sourcing.people_row_guard('to_null:people_run_id')"
    )
    op.execute(
        "CREATE TRIGGER people_page_observations_truncate_guard BEFORE TRUNCATE "
        "ON sourcing.people_page_observations FOR EACH STATEMENT "
        "EXECUTE FUNCTION sourcing.people_truncate_guard()"
    )
    # Same signatures: CREATE OR REPLACE keeps each function's owner, ACL
    # (EXECUTE still revoked from PUBLIC, existing grants intact), SECURITY
    # DEFINER and fixed search_path.
    for statement in (OVERDUE, PURGE, ERASE):
        op.execute(statement)


def downgrade() -> None:
    """Downgrade schema."""
    for statement in (PREVIOUS_OVERDUE, PREVIOUS_PURGE, PREVIOUS_ERASE):
        op.execute(statement)
    # ### commands auto generated by Alembic - please adjust! ###
    op.drop_index('people_page_observations_scan_key', table_name='people_page_observations', schema='sourcing')
    op.drop_index('people_page_observations_run_idx', table_name='people_page_observations', schema='sourcing')
    op.drop_index('people_page_observations_observed_idx', table_name='people_page_observations', schema='sourcing')
    op.drop_index('people_page_observations_chronology_idx', table_name='people_page_observations', schema='sourcing')
    op.drop_table('people_page_observations', schema='sourcing')
    # ### end Alembic commands ###
