"""add people tables

Revision ID: b06e02a4656b
Revises: 0e7063f774f7
Create Date: 2026-10-21 16:46:27.504323


PR #8 Stage 2: people and contact evidence persistence. Sourcing schema
only; no existing table, function or trigger is changed, and no foreign key
points outside the people tables. See docs/people/DESIGN.md sections 8, 12
and 18.

- 13 tables (D15 + D19): runs, collection states, provider attempts, pages,
  page revisions, persons, affiliations, roles, contact channels, evidence,
  listing absences, suppressions and erasure requests.
- sourcing.people_row_guard(): deny-by-default UPDATE guard (every column
  not named in the trigger arguments is immutable; named ones follow a rule:
  free, to_null, set_once, widen_min, widen_max, only_true), and DELETE only
  by the table owner - i.e. only inside the SECURITY DEFINER functions below
  once the application runs as a separate, non-owner role (gate P2).
- sourcing.people_truncate_guard(): no TRUNCATE on any people table.
- SECURITY DEFINER functions, each with a fixed search_path
  (pg_catalog, pg_temp), schema-qualified bodies, no dynamic SQL, and
  EXECUTE revoked from PUBLIC. Nothing is granted here: roles are a
  deployment concern (app/db/people_privileges.py holds the grants).
  - people_erase_register / people_erase_preview / people_erase: erasure and
    opt-out, one transaction, under the exclusive people write lock.
  - people_purge(limit): retention, in bounded chunks, same lock.
  - people_retention_overdue(): what retention still owes (verification).
- Retention values (90 / 365 days) are PROVISIONAL (D5) and mirror
  app/domain/people_retention.DEFAULT_RETENTION_POLICY; a test holds them
  in parity.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'b06e02a4656b'
down_revision: Union[str, Sequence[str], None] = '0e7063f774f7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The people write lock (7365000108, inlined in the SQL below): batches take
# it shared, erasure and retention exclusive. A test holds it equal to
# app/db/people_suppression.PEOPLE_WRITE_LOCK.

ROW_GUARD = r'''
CREATE FUNCTION sourcing.people_row_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    arg text;
    rule text;
    col text;
    masked text[] := '{}';
    new_row jsonb;
    old_row jsonb;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            WHERE c.oid = TG_RELID
              AND c.relowner = (SELECT r.oid FROM pg_catalog.pg_roles r WHERE r.rolname = current_user)
        ) THEN
            RAISE EXCEPTION 'sourcing.% rows are removed only by retention or erasure', TG_TABLE_NAME
                USING ERRCODE = '55000';
        END IF;
        RETURN OLD;
    END IF;
    new_row := pg_catalog.to_jsonb(NEW);
    old_row := pg_catalog.to_jsonb(OLD);
    -- TG_ARGV is NULL for a trigger with no arguments (fully immutable rows).
    FOREACH arg IN ARRAY COALESCE(TG_ARGV, '{}'::text[]) LOOP
        rule := pg_catalog.split_part(arg, ':', 1);
        col := pg_catalog.split_part(arg, ':', 2);
        masked := masked || col;
        CONTINUE WHEN new_row -> col IS NOT DISTINCT FROM old_row -> col;
        IF rule = 'free' THEN
            NULL;
        ELSIF rule = 'to_null' THEN
            IF new_row -> col <> 'null'::jsonb THEN
                RAISE EXCEPTION 'sourcing.%.% may only be cleared', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSIF rule = 'set_once' THEN
            IF old_row -> col <> 'null'::jsonb THEN
                RAISE EXCEPTION 'sourcing.%.% may be set only once', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSIF rule = 'only_true' THEN
            IF new_row -> col <> 'true'::jsonb THEN
                RAISE EXCEPTION 'sourcing.%.% may only become true', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSIF rule = 'widen_min' THEN
            IF new_row ->> col IS NULL
               OR (new_row ->> col)::timestamptz > (old_row ->> col)::timestamptz THEN
                RAISE EXCEPTION 'sourcing.%.% may only move earlier', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSIF rule = 'widen_max' THEN
            IF new_row ->> col IS NULL
               OR (new_row ->> col)::timestamptz < (old_row ->> col)::timestamptz THEN
                RAISE EXCEPTION 'sourcing.%.% may only move later', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSE
            RAISE EXCEPTION 'unknown people guard rule %', rule USING ERRCODE = '55000';
        END IF;
    END LOOP;
    IF (new_row - masked) IS DISTINCT FROM (old_row - masked) THEN
        RAISE EXCEPTION 'sourcing.% rows are immutable outside their documented columns',
            TG_TABLE_NAME USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;
'''

TRUNCATE_GUARD = r'''
CREATE FUNCTION sourcing.people_truncate_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'sourcing.% cannot be truncated', TG_TABLE_NAME USING ERRCODE = '55000';
END;
$$;
'''

# Identifier validation shared by preview and erase. Errors name no value.
# Multi-argument unnest(a, b, ...) is FROM-clause syntax that only exists
# unqualified; the fixed search_path (pg_catalog first) resolves it.
CHECK_IDENTIFIERS = r'''
CREATE FUNCTION sourcing.people_check_identifiers(p_kinds text[], p_domains text[], p_values text[])
RETURNS void
LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF p_kinds IS NULL OR p_domains IS NULL OR p_values IS NULL
       OR pg_catalog.cardinality(p_kinds) NOT BETWEEN 1 AND 1000
       OR pg_catalog.cardinality(p_domains) <> pg_catalog.cardinality(p_kinds)
       OR pg_catalog.cardinality(p_values) <> pg_catalog.cardinality(p_kinds)
       OR EXISTS (
           SELECT 1
           FROM unnest(p_kinds, p_domains, p_values) AS s(k, dom, val)
           WHERE k IS NULL OR val IS NULL
              OR k NOT IN ('domain', 'person', 'person_any_domain', 'email', 'profile')
              OR (k = 'person' AND (dom IS NULL OR dom !~ '^[a-z0-9.-]{1,253}$'
                                    OR val !~ '^[0-9a-f]{64}$'))
              OR (k = 'person_any_domain' AND (dom IS NOT NULL OR val !~ '^[0-9a-f]{64}$'))
              OR (k IN ('email', 'profile') AND (dom IS NOT NULL
                                                 OR pg_catalog.char_length(val) NOT BETWEEN 1 AND 300))
              OR (k = 'domain' AND (dom IS NOT NULL OR val !~ '^[a-z0-9.-]{1,253}$'))
       ) THEN
        RAISE EXCEPTION 'people erasure: invalid identifiers' USING ERRCODE = 'PE003';
    END IF;
END;
$$;
'''

# Persons a set of identifiers names directly (not via a domain opt-out).
_MATCH = '''
    EXISTS (
        SELECT 1 FROM unnest(p_kinds, p_domains, p_values) AS s(k, dom, val)
        WHERE (s.k = 'person' AND p.domain = s.dom AND p.name_key = s.val)
           OR (s.k = 'person_any_domain' AND p.name_key = s.val)
           OR (s.k IN ('email', 'profile') AND EXISTS (
                   SELECT 1 FROM sourcing.contact_channels c
                   WHERE c.person_id = p.id
                     AND c.kind = CASE s.k WHEN 'email' THEN 'email' ELSE 'profile_link' END
                     AND c.value_key = s.val))
    )'''

PREVIEW = r'''
CREATE FUNCTION sourcing.people_erase_preview(p_kinds text[], p_domains text[], p_values text[])
RETURNS TABLE (person_id uuid, kind text, domain text, value text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
BEGIN
    PERFORM sourcing.people_check_identifiers(p_kinds, p_domains, p_values);
    RETURN QUERY
    WITH matched AS (
        SELECT p.id, p.domain, p.name_key FROM sourcing.persons p
        WHERE ''' + _MATCH + r'''
    )
    SELECT m.id, 'person'::text, m.domain, m.name_key FROM matched m
    UNION ALL
    SELECT m.id,
           CASE c.kind WHEN 'email' THEN 'email' ELSE 'profile' END,
           NULL::text,
           c.value_key
    FROM matched m JOIN sourcing.contact_channels c ON c.person_id = m.id;
END;
$$;
'''

REGISTER = r'''
CREATE FUNCTION sourcing.people_erase_register(p_request_id uuid, p_request_ref text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_ref text;
    v_status text;
BEGIN
    IF p_request_id IS NULL OR p_request_ref IS NULL
       OR p_request_ref !~ '^[A-Za-z0-9._:-]{1,64}$' THEN
        RAISE EXCEPTION 'people erasure: invalid request' USING ERRCODE = 'PE003';
    END IF;
    INSERT INTO sourcing.people_erasure_requests (id, request_ref)
    VALUES (p_request_id, p_request_ref)
    ON CONFLICT (id) DO NOTHING;
    SELECT r.request_ref, r.status INTO v_ref, v_status
    FROM sourcing.people_erasure_requests r WHERE r.id = p_request_id;
    IF v_ref <> p_request_ref THEN
        RAISE EXCEPTION 'people erasure: request conflict' USING ERRCODE = 'PE001';
    END IF;
    RETURN v_status;
END;
$$;
'''

ERASE = r'''
CREATE FUNCTION sourcing.people_erase(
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
    v_direct := ARRAY(SELECT p.id FROM sourcing.persons p WHERE ''' + _MATCH + r''');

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

# Shared by purge and overdue: what is past retention right now.
PURGE = r'''
CREATE FUNCTION sourcing.people_purge(p_limit integer)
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

OVERDUE = r'''
CREATE FUNCTION sourcing.people_retention_overdue()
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

WINDOW = ("widen_min:first_observed_at", "widen_max:last_observed_at")
COMPLETION = ("completed_at", "executed_by", "fingerprint", "persons_deleted",
    "affiliations_deleted", "roles_deleted", "channels_deleted", "evidence_deleted",
    "absences_deleted", "revisions_deleted", "pages_deleted", "suppressions_added")
ROW_GUARDED = (
    ("people_provider_attempts", ("to_null:people_run_id",)),
    ("people_pages", WINDOW),
    ("people_page_revisions", (*WINDOW, "only_true:complete")),
    ("persons", (*WINDOW, "free:display_name", "free:updated_at")),
    ("person_affiliations", WINDOW),
    ("person_roles", (*WINDOW, "free:title", "free:function", "free:seniority", "free:lexicon_version")),
    ("contact_channels", (*WINDOW, "free:value", "free:origin")),
    ("people_evidence", ()),
    ("person_listing_absences", ()),
    ("people_suppressions", ()),
    ("people_erasure_requests", ("free:status", *(f"set_once:{c}" for c in COMPLETION))),
)
ALL_TABLES = ("people_runs", "people_collection_states", *(t for t, _ in ROW_GUARDED))
FUNCTIONS = (
    "sourcing.people_erase(uuid, text, text[], text[], text[], text[], integer[], uuid[], boolean[])",
    "sourcing.people_erase_preview(text[], text[], text[])",
    "sourcing.people_erase_register(uuid, text)",
    "sourcing.people_purge(integer)",
    "sourcing.people_retention_overdue()",
    "sourcing.people_check_identifiers(text[], text[], text[])",
)


def _install_guards_and_functions() -> None:
    op.execute(ROW_GUARD)
    op.execute(TRUNCATE_GUARD)
    for table, rules in ROW_GUARDED:
        args = ", ".join(f"'{rule}'" for rule in rules)
        op.execute(
            f"CREATE TRIGGER {table}_row_guard BEFORE UPDATE OR DELETE ON sourcing.{table} "
            f"FOR EACH ROW EXECUTE FUNCTION sourcing.people_row_guard({args})"
        )
    for table in ALL_TABLES:
        op.execute(
            f"CREATE TRIGGER {table}_truncate_guard BEFORE TRUNCATE ON sourcing.{table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION sourcing.people_truncate_guard()"
        )
    for statement in (CHECK_IDENTIFIERS, OVERDUE, PREVIEW, REGISTER, ERASE, PURGE):
        op.execute(statement)
    # Nothing is granted: roles are deployment (app/db/people_privileges.py).
    for signature in FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    for name in ("people_row_guard()", "people_truncate_guard()"):
        op.execute(f"REVOKE ALL ON FUNCTION sourcing.{name} FROM PUBLIC")

def upgrade() -> None:
    """Upgrade schema."""
    # ### commands auto generated by Alembic - please adjust! ###
    op.create_table('people_erasure_requests',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('request_ref', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), server_default=sa.text("'received'"), nullable=False),
    sa.Column('received_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('executed_by', sa.Text(), nullable=True),
    sa.Column('fingerprint', sa.Text(), nullable=True),
    sa.Column('persons_deleted', sa.Integer(), nullable=True),
    sa.Column('affiliations_deleted', sa.Integer(), nullable=True),
    sa.Column('roles_deleted', sa.Integer(), nullable=True),
    sa.Column('channels_deleted', sa.Integer(), nullable=True),
    sa.Column('evidence_deleted', sa.Integer(), nullable=True),
    sa.Column('absences_deleted', sa.Integer(), nullable=True),
    sa.Column('revisions_deleted', sa.Integer(), nullable=True),
    sa.Column('pages_deleted', sa.Integer(), nullable=True),
    sa.Column('suppressions_added', sa.Integer(), nullable=True),
    sa.CheckConstraint("(status = 'completed') = (completed_at IS NOT NULL AND executed_by IS NOT NULL AND fingerprint IS NOT NULL AND persons_deleted IS NOT NULL AND affiliations_deleted IS NOT NULL AND roles_deleted IS NOT NULL AND channels_deleted IS NOT NULL AND evidence_deleted IS NOT NULL AND absences_deleted IS NOT NULL AND revisions_deleted IS NOT NULL AND pages_deleted IS NOT NULL AND suppressions_added IS NOT NULL) AND (status = 'received') = (completed_at IS NULL AND executed_by IS NULL AND fingerprint IS NULL AND persons_deleted IS NULL AND affiliations_deleted IS NULL AND roles_deleted IS NULL AND channels_deleted IS NULL AND evidence_deleted IS NULL AND absences_deleted IS NULL AND revisions_deleted IS NULL AND pages_deleted IS NULL AND suppressions_added IS NULL)", name='people_erasure_requests_completion_check'),
    sa.CheckConstraint("fingerprint IS NULL OR fingerprint ~ '^[0-9a-f]{64}$'", name='people_erasure_requests_fingerprint_check'),
    sa.CheckConstraint("request_ref ~ '^[A-Za-z0-9._:-]{1,64}$'", name='people_erasure_requests_ref_check'),
    sa.CheckConstraint("status IN ('received', 'completed')", name='people_erasure_requests_status_check'),
    sa.CheckConstraint('(persons_deleted IS NULL OR persons_deleted >= 0) AND (affiliations_deleted IS NULL OR affiliations_deleted >= 0) AND (roles_deleted IS NULL OR roles_deleted >= 0) AND (channels_deleted IS NULL OR channels_deleted >= 0) AND (evidence_deleted IS NULL OR evidence_deleted >= 0) AND (absences_deleted IS NULL OR absences_deleted >= 0) AND (revisions_deleted IS NULL OR revisions_deleted >= 0) AND (pages_deleted IS NULL OR pages_deleted >= 0) AND (suppressions_added IS NULL OR suppressions_added >= 0)', name='people_erasure_requests_counts_check'),
    sa.CheckConstraint('executed_by IS NULL OR char_length(executed_by) BETWEEN 1 AND 63', name='people_erasure_requests_executed_by_check'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_table('people_pages',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('normalized_url', sa.Text(), nullable=False),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('char_length(domain) BETWEEN 1 AND 253', name='people_pages_domain_check'),
    sa.CheckConstraint('char_length(normalized_url) BETWEEN 1 AND 2048', name='people_pages_url_check'),
    sa.CheckConstraint('first_observed_at <= last_observed_at', name='people_pages_window_check'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('people_pages_domain_url_key', 'people_pages', ['domain', 'normalized_url'], unique=True, schema='sourcing')
    op.create_index('people_pages_last_observed_idx', 'people_pages', ['last_observed_at'], unique=False, schema='sourcing')
    op.create_table('people_runs',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('request_id', sa.Text(), nullable=False),
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), server_default=sa.text("'pending'"), nullable=False),
    sa.Column('attempt', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('claim_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('collection_status', sa.Text(), nullable=True),
    sa.Column('error_code', sa.Text(), nullable=True),
    sa.Column('error_message', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("(status = 'failed') = (error_code IS NOT NULL)", name='people_runs_failed_check'),
    sa.CheckConstraint("collection_status IS NULL OR collection_status in ('ok', 'partial', 'failed')", name='people_runs_collection_status_check'),
    sa.CheckConstraint("error_code IS NULL OR error_code in ('no_providers_enabled', 'collection_failed', 'persistence_failed', 'collection_in_progress', 'collection_disabled', 'dispatch_failed', 'run_abandoned', 'domain_suppressed', 'suppression_unavailable', 'unexpected_error')", name='people_runs_error_code_check'),
    sa.CheckConstraint("status <> 'completed' OR collection_status IN ('ok', 'partial')", name='people_runs_completed_check'),
    sa.CheckConstraint("status <> 'running' OR claim_expires_at IS NOT NULL", name='people_runs_running_check'),
    sa.CheckConstraint("status in ('pending', 'running', 'completed', 'failed')", name='people_runs_status_check'),
    sa.CheckConstraint('(error_code IS NULL) = (error_message IS NULL)', name='people_runs_error_pair_check'),
    sa.CheckConstraint('attempt >= 0', name='people_runs_attempt_check'),
    sa.CheckConstraint('char_length(domain) BETWEEN 1 AND 253', name='people_runs_domain_check'),
    sa.CheckConstraint('char_length(request_id) BETWEEN 1 AND 255', name='people_runs_request_id_check'),
    sa.CheckConstraint('error_message IS NULL OR char_length(error_message) <= 200', name='people_runs_error_message_length_check'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('people_runs_created_idx', 'people_runs', ['created_at'], unique=False, schema='sourcing')
    op.create_index('people_runs_pending_created_idx', 'people_runs', ['created_at'], unique=False, schema='sourcing', postgresql_where=sa.text("status = 'pending'"))
    op.create_index('people_runs_request_id_key', 'people_runs', ['request_id'], unique=True, schema='sourcing')
    op.create_index('people_runs_running_claim_idx', 'people_runs', ['claim_expires_at'], unique=False, schema='sourcing', postgresql_where=sa.text("status = 'running'"))
    op.create_table('persons',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('name_key', sa.Text(), nullable=False),
    sa.Column('display_name', sa.Text(), nullable=False),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("name_key ~ '^[0-9a-f]{64}$'", name='persons_name_key_check'),
    sa.CheckConstraint('char_length(display_name) BETWEEN 1 AND 120', name='persons_display_name_check'),
    sa.CheckConstraint('char_length(domain) BETWEEN 1 AND 253', name='persons_domain_check'),
    sa.CheckConstraint('first_observed_at <= last_observed_at', name='persons_window_check'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('id', 'domain', name='persons_id_domain_key'),
    schema='sourcing'
    )
    op.create_index('persons_domain_name_key', 'persons', ['domain', 'name_key'], unique=True, schema='sourcing')
    op.create_index('persons_last_observed_idx', 'persons', ['last_observed_at'], unique=False, schema='sourcing')
    op.create_index('persons_name_key_idx', 'persons', ['name_key'], unique=False, schema='sourcing')
    op.create_table('contact_channels',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('subject', sa.Text(), nullable=False),
    sa.Column('person_id', sa.UUID(), nullable=True),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('value', sa.Text(), nullable=False),
    sa.Column('value_key', sa.Text(), nullable=False),
    sa.Column('origin', sa.Text(), nullable=False),
    sa.Column('verification', sa.Text(), server_default=sa.text("'unverified'"), nullable=False),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("(subject = 'person') = (person_id IS NOT NULL)", name='contact_channels_subject_owner_check'),
    sa.CheckConstraint("char_length(value) BETWEEN 1 AND 300 AND char_length(value_key) BETWEEN 1 AND 300 AND (kind <> 'email' OR (char_length(value) <= 254 AND char_length(value_key) <= 254))", name='contact_channels_length_check'),
    sa.CheckConstraint("kind <> 'email' OR origin <> 'page_link'", name='contact_channels_email_origin_check'),
    sa.CheckConstraint("kind <> 'profile_link' OR (subject = 'person' AND origin IN ('page_link', 'page_jsonld'))", name='contact_channels_profile_check'),
    sa.CheckConstraint("kind in ('email', 'profile_link')", name='contact_channels_kind_check'),
    sa.CheckConstraint("origin in ('page_mailto', 'page_text', 'page_jsonld', 'page_link')", name='contact_channels_origin_check'),
    sa.CheckConstraint("subject in ('person', 'company')", name='contact_channels_subject_check'),
    sa.CheckConstraint("verification = 'unverified'", name='contact_channels_unverified_check'),
    sa.CheckConstraint('char_length(domain) BETWEEN 1 AND 253', name='contact_channels_domain_check'),
    sa.CheckConstraint('first_observed_at <= last_observed_at', name='contact_channels_window_check'),
    sa.ForeignKeyConstraint(['person_id', 'domain'], ['sourcing.persons.id', 'sourcing.persons.domain'], name='contact_channels_person_fkey', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('contact_channels_last_observed_idx', 'contact_channels', ['last_observed_at'], unique=False, schema='sourcing')
    op.create_index('contact_channels_owner_key', 'contact_channels', ['domain', 'kind', 'value_key'], unique=True, schema='sourcing')
    op.create_index('contact_channels_person_idx', 'contact_channels', ['person_id'], unique=False, schema='sourcing')
    op.create_index('contact_channels_value_idx', 'contact_channels', ['kind', 'value_key'], unique=False, schema='sourcing')
    op.create_table('people_collection_states',
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('provider', sa.Text(), nullable=False),
    sa.Column('lease_run_id', sa.UUID(), nullable=True),
    sa.Column('lease_epoch', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_attempt_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_attempt_run_id', sa.UUID(), nullable=True),
    sa.Column('last_attempt_outcome', sa.Text(), nullable=True),
    sa.Column('last_failure_code', sa.Text(), nullable=True),
    sa.Column('last_usable_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_complete_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('consecutive_failures', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("last_attempt_outcome IS NULL OR last_attempt_outcome in ('no_sources', 'succeeded', 'partial', 'failed')", name='people_collection_states_outcome_check'),
    sa.CheckConstraint("last_failure_code IS NULL OR last_failure_code in ('unsafe_url', 'redirect_rejected', 'response_too_large', 'unsupported_content', 'timeout', 'network_error', 'not_found', 'rate_limited', 'provider_unavailable', 'unexpected_status', 'robots_disallowed', 'robots_unavailable', 'malformed_content', 'budget_exhausted', 'deadline_exceeded', 'item_limit_reached', 'identity_unavailable', 'suppression_unavailable', 'persist_failed', 'unexpected_error')", name='people_collection_states_failure_code_check'),
    sa.CheckConstraint("provider in ('first_party')", name='people_collection_states_provider_check'),
    sa.CheckConstraint('char_length(domain) BETWEEN 1 AND 253', name='people_collection_states_domain_check'),
    sa.CheckConstraint('consecutive_failures >= 0', name='people_collection_states_failures_check'),
    sa.CheckConstraint('lease_epoch >= 0', name='people_collection_states_epoch_check'),
    sa.ForeignKeyConstraint(['last_attempt_run_id'], ['sourcing.people_runs.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['lease_run_id'], ['sourcing.people_runs.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('domain', 'provider'),
    schema='sourcing'
    )
    op.create_table('people_page_revisions',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('page_id', sa.UUID(), nullable=False),
    sa.Column('revision_hash', sa.Text(), nullable=False),
    sa.Column('complete', sa.Boolean(), nullable=False),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("revision_hash ~ '^[0-9a-f]{64}$'", name='people_page_revisions_hash_check'),
    sa.CheckConstraint('first_observed_at <= last_observed_at', name='people_page_revisions_window_check'),
    sa.ForeignKeyConstraint(['page_id'], ['sourcing.people_pages.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('people_page_revisions_last_observed_idx', 'people_page_revisions', ['last_observed_at'], unique=False, schema='sourcing')
    op.create_index('people_page_revisions_page_hash_key', 'people_page_revisions', ['page_id', 'revision_hash'], unique=True, schema='sourcing')
    op.create_table('people_suppressions',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('key_hmac', sa.Text(), nullable=True),
    sa.Column('key_version', sa.Integer(), nullable=True),
    sa.Column('domain', sa.Text(), nullable=True),
    sa.Column('subject_id', sa.UUID(), nullable=True),
    sa.Column('origin', sa.Text(), nullable=False),
    sa.Column('erasure_request_id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("(kind = 'domain') = (domain IS NOT NULL) AND (kind = 'domain') = (key_hmac IS NULL) AND (key_hmac IS NULL) = (key_version IS NULL) AND (kind = 'domain' OR subject_id IS NOT NULL)", name='people_suppressions_shape_check'),
    sa.CheckConstraint("domain IS NULL OR domain ~ '^[a-z0-9.-]{1,253}$'", name='people_suppressions_domain_check'),
    sa.CheckConstraint("key_hmac IS NULL OR key_hmac ~ '^[0-9a-f]{64}$'", name='people_suppressions_hmac_check'),
    sa.CheckConstraint("kind in ('domain', 'person', 'person_any_domain', 'email', 'profile')", name='people_suppressions_kind_check'),
    sa.CheckConstraint("origin in ('opt_out', 'erasure_request', 'domain_opt_out')", name='people_suppressions_origin_check'),
    sa.CheckConstraint('key_version IS NULL OR key_version > 0', name='people_suppressions_version_check'),
    sa.ForeignKeyConstraint(['erasure_request_id'], ['sourcing.people_erasure_requests.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('people_suppressions_domain_key', 'people_suppressions', ['domain'], unique=True, schema='sourcing', postgresql_where=sa.text("kind = 'domain'"))
    op.create_index('people_suppressions_hmac_key', 'people_suppressions', ['kind', 'key_version', 'key_hmac'], unique=True, schema='sourcing', postgresql_where=sa.text("kind <> 'domain'"))
    op.create_index('people_suppressions_request_idx', 'people_suppressions', ['erasure_request_id'], unique=False, schema='sourcing')
    op.create_index('people_suppressions_version_idx', 'people_suppressions', ['key_version'], unique=False, schema='sourcing')
    op.create_table('person_affiliations',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('person_id', sa.UUID(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("kind in ('staff', 'board', 'advisor')", name='person_affiliations_kind_check'),
    sa.CheckConstraint('first_observed_at <= last_observed_at', name='person_affiliations_window_check'),
    sa.ForeignKeyConstraint(['person_id'], ['sourcing.persons.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('person_affiliations_last_observed_idx', 'person_affiliations', ['last_observed_at'], unique=False, schema='sourcing')
    op.create_index('person_affiliations_person_kind_key', 'person_affiliations', ['person_id', 'kind'], unique=True, schema='sourcing')
    op.create_table('people_provider_attempts',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('people_run_id', sa.UUID(), nullable=True),
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('provider', sa.Text(), nullable=False),
    sa.Column('lease_epoch', sa.BigInteger(), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('outcome', sa.Text(), nullable=False),
    sa.Column('failure_code', sa.Text(), nullable=True),
    sa.Column('stats', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'"), nullable=False),
    sa.Column('recorded_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("(outcome IN ('failed', 'partial')) = (failure_code IS NOT NULL)", name='people_provider_attempts_failure_pair_check'),
    sa.CheckConstraint("failure_code IS NULL OR failure_code in ('unsafe_url', 'redirect_rejected', 'response_too_large', 'unsupported_content', 'timeout', 'network_error', 'not_found', 'rate_limited', 'provider_unavailable', 'unexpected_status', 'robots_disallowed', 'robots_unavailable', 'malformed_content', 'budget_exhausted', 'deadline_exceeded', 'item_limit_reached', 'identity_unavailable', 'suppression_unavailable', 'persist_failed', 'unexpected_error')", name='people_provider_attempts_failure_code_check'),
    sa.CheckConstraint("outcome in ('no_sources', 'succeeded', 'partial', 'failed')", name='people_provider_attempts_outcome_check'),
    sa.CheckConstraint("provider in ('first_party')", name='people_provider_attempts_provider_check'),
    sa.CheckConstraint('jsonb_typeof(stats) = \'object\' AND NOT jsonb_path_exists(stats - \'limits_hit\', \'$.* ? (@.type() != "number")\') AND jsonb_typeof(COALESCE(stats -> \'limits_hit\', \'[]\'::jsonb)) = \'array\' AND NOT jsonb_path_exists(COALESCE(stats -> \'limits_hit\', \'[]\'::jsonb), \'strict $[*] ? (@.type() != "string" || !(@ like_regex "^[a-z_]{1,40}$"))\')', name='people_provider_attempts_stats_check'),
    sa.ForeignKeyConstraint(['domain', 'provider'], ['sourcing.people_collection_states.domain', 'sourcing.people_collection_states.provider'], name='people_provider_attempts_state_fkey', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['people_run_id'], ['sourcing.people_runs.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('people_provider_attempts_recorded_idx', 'people_provider_attempts', ['recorded_at'], unique=False, schema='sourcing')
    op.create_index('people_provider_attempts_run_provider_epoch_key', 'people_provider_attempts', ['people_run_id', 'provider', 'lease_epoch'], unique=True, schema='sourcing')
    op.create_index('people_provider_attempts_state_idx', 'people_provider_attempts', ['domain', 'provider'], unique=False, schema='sourcing')
    op.create_table('person_listing_absences',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('person_id', sa.UUID(), nullable=False),
    sa.Column('revision_id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['person_id'], ['sourcing.persons.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['revision_id'], ['sourcing.people_page_revisions.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('person_listing_absences_person_revision_key', 'person_listing_absences', ['person_id', 'revision_id'], unique=True, schema='sourcing')
    op.create_index('person_listing_absences_revision_idx', 'person_listing_absences', ['revision_id'], unique=False, schema='sourcing')
    op.create_table('person_roles',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('affiliation_id', sa.UUID(), nullable=False),
    sa.Column('title_key', sa.Text(), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('function', sa.Text(), nullable=False),
    sa.Column('seniority', sa.Text(), nullable=False),
    sa.Column('lexicon_version', sa.Text(), nullable=False),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("function in ('executive', 'engineering', 'product', 'design', 'data', 'security', 'sales', 'marketing', 'customer', 'people', 'recruiting', 'finance', 'legal', 'operations', 'other', 'unknown')", name='person_roles_function_check'),
    sa.CheckConstraint("seniority in ('founder', 'c_level', 'vp', 'head_or_director', 'manager', 'individual', 'unknown')", name='person_roles_seniority_check'),
    sa.CheckConstraint("title_key ~ '^[0-9a-f]{64}$'", name='person_roles_title_key_check'),
    sa.CheckConstraint('char_length(lexicon_version) BETWEEN 1 AND 16', name='person_roles_lexicon_version_check'),
    sa.CheckConstraint('char_length(title) BETWEEN 1 AND 200', name='person_roles_title_check'),
    sa.CheckConstraint('first_observed_at <= last_observed_at', name='person_roles_window_check'),
    sa.ForeignKeyConstraint(['affiliation_id'], ['sourcing.person_affiliations.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('person_roles_affiliation_title_key', 'person_roles', ['affiliation_id', 'title_key'], unique=True, schema='sourcing')
    op.create_index('person_roles_last_observed_idx', 'person_roles', ['last_observed_at'], unique=False, schema='sourcing')
    op.create_table('people_evidence',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('revision_id', sa.UUID(), nullable=False),
    sa.Column('affiliation_id', sa.UUID(), nullable=True),
    sa.Column('role_id', sa.UUID(), nullable=True),
    sa.Column('channel_id', sa.UUID(), nullable=True),
    sa.Column('method', sa.Text(), nullable=False),
    sa.Column('extractor_version', sa.Text(), nullable=False),
    sa.Column('excerpt', sa.Text(), nullable=False),
    sa.Column('excerpt_sha256', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("excerpt_sha256 ~ '^[0-9a-f]{64}$'", name='people_evidence_excerpt_sha_check'),
    sa.CheckConstraint("method in ('jsonld_person', 'microdata_person', 'repeated_card')", name='people_evidence_method_check'),
    sa.CheckConstraint('char_length(excerpt) BETWEEN 1 AND 300', name='people_evidence_excerpt_check'),
    sa.CheckConstraint('char_length(extractor_version) BETWEEN 1 AND 16', name='people_evidence_extractor_version_check'),
    sa.CheckConstraint('num_nonnulls(affiliation_id, role_id, channel_id) = 1', name='people_evidence_one_target_check'),
    sa.ForeignKeyConstraint(['affiliation_id'], ['sourcing.person_affiliations.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['channel_id'], ['sourcing.contact_channels.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['revision_id'], ['sourcing.people_page_revisions.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['role_id'], ['sourcing.person_roles.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    schema='sourcing'
    )
    op.create_index('people_evidence_affiliation_key', 'people_evidence', ['affiliation_id', 'revision_id', 'excerpt_sha256'], unique=True, schema='sourcing', postgresql_where=sa.text('affiliation_id IS NOT NULL'))
    op.create_index('people_evidence_channel_key', 'people_evidence', ['channel_id', 'revision_id', 'excerpt_sha256'], unique=True, schema='sourcing', postgresql_where=sa.text('channel_id IS NOT NULL'))
    op.create_index('people_evidence_revision_idx', 'people_evidence', ['revision_id'], unique=False, schema='sourcing')
    op.create_index('people_evidence_role_key', 'people_evidence', ['role_id', 'revision_id', 'excerpt_sha256'], unique=True, schema='sourcing', postgresql_where=sa.text('role_id IS NOT NULL'))
    # ### end Alembic commands ###
    _install_guards_and_functions()


def downgrade() -> None:
    """Downgrade schema."""
    # ### commands auto generated by Alembic - please adjust! ###
    op.drop_index('people_evidence_role_key', table_name='people_evidence', schema='sourcing', postgresql_where=sa.text('role_id IS NOT NULL'))
    op.drop_index('people_evidence_revision_idx', table_name='people_evidence', schema='sourcing')
    op.drop_index('people_evidence_channel_key', table_name='people_evidence', schema='sourcing', postgresql_where=sa.text('channel_id IS NOT NULL'))
    op.drop_index('people_evidence_affiliation_key', table_name='people_evidence', schema='sourcing', postgresql_where=sa.text('affiliation_id IS NOT NULL'))
    op.drop_table('people_evidence', schema='sourcing')
    op.drop_index('person_roles_last_observed_idx', table_name='person_roles', schema='sourcing')
    op.drop_index('person_roles_affiliation_title_key', table_name='person_roles', schema='sourcing')
    op.drop_table('person_roles', schema='sourcing')
    op.drop_index('person_listing_absences_revision_idx', table_name='person_listing_absences', schema='sourcing')
    op.drop_index('person_listing_absences_person_revision_key', table_name='person_listing_absences', schema='sourcing')
    op.drop_table('person_listing_absences', schema='sourcing')
    op.drop_index('people_provider_attempts_state_idx', table_name='people_provider_attempts', schema='sourcing')
    op.drop_index('people_provider_attempts_run_provider_epoch_key', table_name='people_provider_attempts', schema='sourcing')
    op.drop_index('people_provider_attempts_recorded_idx', table_name='people_provider_attempts', schema='sourcing')
    op.drop_table('people_provider_attempts', schema='sourcing')
    op.drop_index('person_affiliations_person_kind_key', table_name='person_affiliations', schema='sourcing')
    op.drop_index('person_affiliations_last_observed_idx', table_name='person_affiliations', schema='sourcing')
    op.drop_table('person_affiliations', schema='sourcing')
    op.drop_index('people_suppressions_version_idx', table_name='people_suppressions', schema='sourcing')
    op.drop_index('people_suppressions_request_idx', table_name='people_suppressions', schema='sourcing')
    op.drop_index('people_suppressions_hmac_key', table_name='people_suppressions', schema='sourcing', postgresql_where=sa.text("kind <> 'domain'"))
    op.drop_index('people_suppressions_domain_key', table_name='people_suppressions', schema='sourcing', postgresql_where=sa.text("kind = 'domain'"))
    op.drop_table('people_suppressions', schema='sourcing')
    op.drop_index('people_page_revisions_page_hash_key', table_name='people_page_revisions', schema='sourcing')
    op.drop_index('people_page_revisions_last_observed_idx', table_name='people_page_revisions', schema='sourcing')
    op.drop_table('people_page_revisions', schema='sourcing')
    op.drop_table('people_collection_states', schema='sourcing')
    op.drop_index('contact_channels_value_idx', table_name='contact_channels', schema='sourcing')
    op.drop_index('contact_channels_person_idx', table_name='contact_channels', schema='sourcing')
    op.drop_index('contact_channels_owner_key', table_name='contact_channels', schema='sourcing')
    op.drop_index('contact_channels_last_observed_idx', table_name='contact_channels', schema='sourcing')
    op.drop_table('contact_channels', schema='sourcing')
    op.drop_index('persons_name_key_idx', table_name='persons', schema='sourcing')
    op.drop_index('persons_last_observed_idx', table_name='persons', schema='sourcing')
    op.drop_index('persons_domain_name_key', table_name='persons', schema='sourcing')
    op.drop_table('persons', schema='sourcing')
    op.drop_index('people_runs_running_claim_idx', table_name='people_runs', schema='sourcing', postgresql_where=sa.text("status = 'running'"))
    op.drop_index('people_runs_request_id_key', table_name='people_runs', schema='sourcing')
    op.drop_index('people_runs_pending_created_idx', table_name='people_runs', schema='sourcing', postgresql_where=sa.text("status = 'pending'"))
    op.drop_index('people_runs_created_idx', table_name='people_runs', schema='sourcing')
    op.drop_table('people_runs', schema='sourcing')
    op.drop_index('people_pages_last_observed_idx', table_name='people_pages', schema='sourcing')
    op.drop_index('people_pages_domain_url_key', table_name='people_pages', schema='sourcing')
    op.drop_table('people_pages', schema='sourcing')
    op.drop_table('people_erasure_requests', schema='sourcing')
    # ### end Alembic commands ###
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("DROP FUNCTION sourcing.people_truncate_guard()")
    op.execute("DROP FUNCTION sourcing.people_row_guard()")
