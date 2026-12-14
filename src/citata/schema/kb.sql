-- citata content model. Target: PostgreSQL 18. Plain SQL, no ORM.
--
-- A corpus is a body of documents under one set of rules. A work is one document, independent of amendments.
-- A version is the text of a work as issued or amended. A provision is one addressable piece of a version
-- (an article, a paragraph, a numbered item): the unit that is searched and cited.
--
-- Controls that hold even if application code is wrong (self-test: selftest.sql):
--   * provisions and assets are never changed or deleted;
--   * provisions can only be added to a version that is not yet confirmed;
--   * a version's identity and source never change, and it is never deleted;
--   * once confirmed, a version can only be given its end (effective_to, end_reason), once;
--   * a version of a corpus with effective dates cannot be confirmed without a start date or without provisions;
--   * two confirmed versions of one work are never in force on the same day;
--   * the access log is insert-only, and so is the record of where texts came from (files, fetches, steps);
--   * none of these tables can be emptied with TRUNCATE, which skips row triggers;
--   * a work keeps its citation key and corpus;
--   * once a corpus has works, its key, splitter profile and the rules for what is live
--     (needs_confirmation, has_effective_dates) are fixed.
-- Not built yet: correcting a confirmed version's dates. The earlier value is meant to be
-- kept, so that needs a history table; until then such an update is refused.

CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE SCHEMA kb;

-- ---------------------------------------------------------------------------------------------------------
-- Corpus: this is where a deployment's content is configured. Nothing else names a particular corpus.
-- ---------------------------------------------------------------------------------------------------------
CREATE TABLE kb.corpus (
    corpus_key          text PRIMARY KEY CHECK (corpus_key ~ '^[a-z][a-z0-9_]*$'),
    title               text NOT NULL,
    language            text NOT NULL,                  -- 'zh', 'en', ...
    tokenizer           text NOT NULL,                  -- full-text tokeniser for this corpus, by name
    splitter_profile    text NOT NULL,                  -- which splitter cuts its documents into provisions
    read_rule           text NOT NULL CHECK (read_rule <> '' AND read_rule !~ '[,[:space:]]'),  -- 'all', or one group's key
    needs_confirmation  boolean NOT NULL DEFAULT true,  -- a named person confirms each version before it is live
    has_effective_dates boolean NOT NULL DEFAULT true,  -- false for material with no "in force" notion (papers)
    created_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE kb.work (
    work_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    corpus_key  text NOT NULL REFERENCES kb.corpus,
    cite_key    text NOT NULL UNIQUE CHECK (cite_key <> '' AND cite_key !~ '[@#[:space:]]'),  -- first part of a citation key
    title       text NOT NULL,                          -- as first loaded; each version keeps its own
    issuer      text,
    doc_type    text,
    doc_number  text,                                   -- the issuer's own number, as first loaded; each version keeps its own
    attrs       jsonb NOT NULL DEFAULT '{}',            -- set by the corpus: authors, year and DOI for a paper
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- A file the loading pipeline handled (see 'Where a version's text came from' below).
CREATE TABLE kb.file (
    file_hash  text PRIMARY KEY CHECK (file_hash ~ '^[0-9a-f]{64}$'),
    media_type text NOT NULL CHECK (media_type ~ '^[a-z]+/[a-z0-9.+-]+$'),
    size       bigint NOT NULL CHECK (size >= 0),
    name       text,                                    -- the file's name when first recorded, for people
    added_by   text NOT NULL,
    added_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE kb.version (
    version_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    work_id             bigint NOT NULL REFERENCES kb.work,
    version_date        date NOT NULL,                  -- second part of a citation key
    title               text NOT NULL CHECK (title <> ''),  -- as this version gives it: an amendment may rename a work
    doc_number          text CHECK (doc_number <> ''),  -- the issuer's number of this version; null if not known
    promulgated_on      date,
    effective_from      date,
    effective_to        date,                           -- first day it no longer applies; null while no end is known
    end_reason          text CHECK (end_reason IN ('amended', 'repealed')),
    replaces_version_id bigint REFERENCES kb.version,
    source_url          text,
    source_hash         text NOT NULL REFERENCES kb.file,  -- SHA-256 of the text file loaded (kb.step leads back)
    source_type         text NOT NULL CHECK (source_type ~ '^[a-z]+/[a-z0-9.+-]+$'),  -- media type of that file
    retrieved_at        timestamptz NOT NULL,
    loaded_by           text NOT NULL DEFAULT current_user CHECK (loaded_by <> ''),  -- who ran the load
    confirmed_by        text,
    confirmed_at        timestamptz,                    -- when this deployment's knowledge base took it as fact
    created_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (work_id, version_date),
    CHECK ((confirmed_by IS NULL) = (confirmed_at IS NULL)),
    CHECK ((end_reason IS NULL) = (effective_to IS NULL)),
    CHECK (effective_to IS NULL OR effective_from IS NULL OR effective_to > effective_from),
    -- Two confirmed versions of one work never overlap. Deferred, so ending the old version and confirming
    -- the new one can happen in either order inside one transaction.
    CONSTRAINT version_no_overlap EXCLUDE USING gist
        (work_id WITH =, daterange(effective_from, effective_to) WITH &&)
        WHERE (confirmed_at IS NOT NULL AND effective_from IS NOT NULL)
        DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE kb.provision (
    provision_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    version_id   bigint NOT NULL REFERENCES kb.version,
    path         text NOT NULL CHECK (path <> '' AND path !~ '[@#]'),   -- third part of a citation key; stable across versions
    ordinal      integer NOT NULL,                      -- reading order within the version
    heading_path text NOT NULL DEFAULT '',
    number       text,
    body         text NOT NULL,
    body_hash    text NOT NULL CHECK (body_hash ~ '^[0-9a-f]{64}$'),    -- SHA-256 of body
    wording_hash text NOT NULL CHECK (wording_hash ~ '^[0-9a-f]{64}$'), -- SHA-256 of body without its label (第十条, 3.1.2):
                                                                        -- equal across versions means unchanged wording,
                                                                        -- even where the article was renumbered
    attrs        jsonb NOT NULL DEFAULT '{}',           -- set by the corpus: mandatory clause, commentary, ...
    UNIQUE (version_id, path),
    UNIQUE (version_id, ordinal)
);
CREATE INDEX provision_wording ON kb.provision (wording_hash, version_id);  -- the same article in other versions

CREATE TABLE kb.asset (
    asset_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    provision_id bigint NOT NULL REFERENCES kb.provision,
    kind         text NOT NULL CHECK (kind IN ('table', 'figure', 'formula')),
    ordinal      integer NOT NULL,
    caption      text,
    content      text,                                  -- a table as structured text
    object_hash  text CHECK (object_hash ~ '^[0-9a-f]{64}$'),           -- an image in the object store, by SHA-256
    UNIQUE (provision_id, ordinal),
    CHECK (content IS NOT NULL OR object_hash IS NOT NULL)
);

CREATE TABLE kb.synonym (
    corpus_key text NOT NULL REFERENCES kb.corpus,
    term       text NOT NULL,
    equivalent text NOT NULL,
    added_by   text NOT NULL,
    added_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (corpus_key, term, equivalent),
    CHECK (term <> equivalent)
);

-- Names a provision is known by that its text does not contain, such as the crime names the courts give the articles
-- of a criminal code. A search for the name finds the provision; kb_get shows them. Kept by work and path, as the
-- courts name articles by number, so a name stays with its number in the work's later versions, reworded or not: for
-- a work whose amendments renumber articles, give the names of each version's numbers. Each row says where the name
-- comes from. A search aid, like a synonym: not append-only.
CREATE TABLE kb.provision_name (
    work_id  bigint NOT NULL REFERENCES kb.work,
    path     text NOT NULL CHECK (path <> ''),
    name     text NOT NULL CHECK (name <> '' AND name !~ '^\s|\s$'),
    source   text NOT NULL CHECK (source <> ''),
    added_by text NOT NULL,
    added_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (work_id, path, name)
);

-- A link between two works, or between two provisions.
CREATE TABLE kb.relation (
    relation_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind              text NOT NULL CHECK (kind IN ('amends', 'repeals', 'interprets', 'implements', 'cites')),
    from_work_id      bigint REFERENCES kb.work,
    from_provision_id bigint REFERENCES kb.provision,
    to_work_id        bigint REFERENCES kb.work,
    to_provision_id   bigint REFERENCES kb.provision,
    CHECK ((from_work_id IS NULL) <> (from_provision_id IS NULL)),
    CHECK ((to_work_id IS NULL) <> (to_provision_id IS NULL))
);

-- A link from an object in another system (a check in an audit system, a validation rule in a permit system) to the
-- provision it rests on. The other system owns the object; this table only records the pointer.
CREATE TABLE kb.external_link (
    system       text NOT NULL,
    object_kind  text NOT NULL,
    object_id    text NOT NULL,
    provision_id bigint NOT NULL REFERENCES kb.provision,
    added_by     text NOT NULL,
    added_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (system, object_kind, object_id, provision_id)
);

-- ---------------------------------------------------------------------------------------------------------
-- Where a version's text came from. Every file the loading pipeline handles (an original as downloaded, the text
-- converted from it, the text a person corrected and loaded, a script that built a text) is a kb.file, its bytes in
-- the object store under their SHA-256. A fetch says where and when a file was downloaded; a step says which files
-- another was made from, how and by whom. From a version's own file (kb.version.source_hash), the steps lead back to
-- the files downloaded. All of it is append-only: a record of what happened is never changed.
-- ---------------------------------------------------------------------------------------------------------
CREATE TABLE kb.fetch (
    fetch_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    url         text NOT NULL CHECK (url ~ '^https?://'),  -- as asked for
    final_url   text NOT NULL CHECK (final_url ~ '^https?://'),  -- after redirects: where the bytes came from
    file_hash   text NOT NULL REFERENCES kb.file,
    fetched_at  timestamptz NOT NULL,
    fetched_by  text NOT NULL,
    http_status integer NOT NULL,
    headers     jsonb NOT NULL DEFAULT '{}'             -- the server's Content-Type, Last-Modified, ETag, Date, ...
);
CREATE INDEX fetch_file ON kb.fetch (file_hash);

CREATE TABLE kb.step (
    step_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind        text NOT NULL CHECK (kind IN ('convert', 'edit', 'build')),
                -- convert: citata convert made the output from one original; edit: a person changed the text by hand
                -- (the change is the difference of the two files); build: a script made the output from its inputs
    output_hash text NOT NULL REFERENCES kb.file,
    tool        text NOT NULL,                          -- 'citata 0.0.1', 'by hand', a script's name
    params      jsonb NOT NULL DEFAULT '{}',            -- the options it ran with
    warnings    jsonb NOT NULL DEFAULT '[]',
    note        text,
    done_by     text NOT NULL,
    done_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX step_output ON kb.step (output_hash);

CREATE TABLE kb.step_input (
    step_id   bigint NOT NULL REFERENCES kb.step,
    file_hash text NOT NULL REFERENCES kb.file,
    role      text NOT NULL CHECK (role IN ('source', 'script')),
    PRIMARY KEY (step_id, file_hash)
);

-- Every search and every provision opened. The query text can name a client of the calling system, so this
-- log is as sensitive as that system's own data.
CREATE TABLE kb.access_log (
    log_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at         timestamptz NOT NULL DEFAULT now(),
    person     text NOT NULL,
    session_id text,                                    -- set when an agent acts for the person
    action     text NOT NULL,
    detail     jsonb NOT NULL DEFAULT '{}'
);

-- ---------------------------------------------------------------------------------------------------------
-- Controls
-- ---------------------------------------------------------------------------------------------------------
CREATE FUNCTION kb.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '%: % is not allowed on %.%', 'citata', TG_OP, TG_TABLE_SCHEMA, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END $$;

CREATE TRIGGER provision_append_only BEFORE UPDATE OR DELETE ON kb.provision
    FOR EACH ROW EXECUTE FUNCTION kb.refuse_change();
CREATE TRIGGER asset_append_only BEFORE UPDATE OR DELETE ON kb.asset
    FOR EACH ROW EXECUTE FUNCTION kb.refuse_change();
CREATE TRIGGER access_log_insert_only BEFORE UPDATE OR DELETE ON kb.access_log
    FOR EACH ROW EXECUTE FUNCTION kb.refuse_change();
CREATE TRIGGER version_no_delete BEFORE DELETE ON kb.version
    FOR EACH ROW EXECUTE FUNCTION kb.refuse_change();
CREATE TRIGGER file_append_only BEFORE UPDATE OR DELETE ON kb.file
    FOR EACH ROW EXECUTE FUNCTION kb.refuse_change();
CREATE TRIGGER fetch_append_only BEFORE UPDATE OR DELETE ON kb.fetch
    FOR EACH ROW EXECUTE FUNCTION kb.refuse_change();
CREATE TRIGGER step_append_only BEFORE UPDATE OR DELETE ON kb.step
    FOR EACH ROW EXECUTE FUNCTION kb.refuse_change();
CREATE TRIGGER step_input_append_only BEFORE UPDATE OR DELETE ON kb.step_input
    FOR EACH ROW EXECUTE FUNCTION kb.refuse_change();

-- Row triggers do not fire on TRUNCATE.
CREATE FUNCTION kb.refuse_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'citata: TRUNCATE is not allowed on %.%', TG_TABLE_SCHEMA, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END $$;
CREATE TRIGGER provision_no_truncate BEFORE TRUNCATE ON kb.provision
    FOR EACH STATEMENT EXECUTE FUNCTION kb.refuse_truncate();
CREATE TRIGGER asset_no_truncate BEFORE TRUNCATE ON kb.asset
    FOR EACH STATEMENT EXECUTE FUNCTION kb.refuse_truncate();
CREATE TRIGGER version_no_truncate BEFORE TRUNCATE ON kb.version
    FOR EACH STATEMENT EXECUTE FUNCTION kb.refuse_truncate();
CREATE TRIGGER access_log_no_truncate BEFORE TRUNCATE ON kb.access_log
    FOR EACH STATEMENT EXECUTE FUNCTION kb.refuse_truncate();
CREATE TRIGGER work_no_truncate BEFORE TRUNCATE ON kb.work
    FOR EACH STATEMENT EXECUTE FUNCTION kb.refuse_truncate();
CREATE TRIGGER file_no_truncate BEFORE TRUNCATE ON kb.file
    FOR EACH STATEMENT EXECUTE FUNCTION kb.refuse_truncate();
CREATE TRIGGER fetch_no_truncate BEFORE TRUNCATE ON kb.fetch
    FOR EACH STATEMENT EXECUTE FUNCTION kb.refuse_truncate();
CREATE TRIGGER step_no_truncate BEFORE TRUNCATE ON kb.step
    FOR EACH STATEMENT EXECUTE FUNCTION kb.refuse_truncate();
CREATE TRIGGER step_input_no_truncate BEFORE TRUNCATE ON kb.step_input
    FOR EACH STATEMENT EXECUTE FUNCTION kb.refuse_truncate();

-- A citation key names one work forever: a work is never moved or renamed. Its title, issuer, type, number and
-- attributes as first loaded may be corrected (each version keeps its own title and number).
CREATE FUNCTION kb.guard_work_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.work_id, NEW.corpus_key, NEW.cite_key, NEW.created_at)
       IS DISTINCT FROM (OLD.work_id, OLD.corpus_key, OLD.cite_key, OLD.created_at) THEN
        RAISE EXCEPTION 'citata: work % keeps its citation key and corpus', OLD.cite_key
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER work_guard_update BEFORE UPDATE ON kb.work
    FOR EACH ROW EXECUTE FUNCTION kb.guard_work_update();

-- What is live and in force follows from a corpus's rules, and pinpoints from its splitter: once the corpus holds a
-- work these stay. Turning confirmation off would publish every draft at once. Its title, read rule, language and
-- tokenizer may change (after a change of language or tokenizer, `citata reindex`; searches warn until then).
CREATE FUNCTION kb.guard_corpus_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.corpus_key, NEW.splitter_profile, NEW.needs_confirmation, NEW.has_effective_dates, NEW.created_at)
       IS DISTINCT FROM (OLD.corpus_key, OLD.splitter_profile, OLD.needs_confirmation, OLD.has_effective_dates,
                         OLD.created_at)
       AND EXISTS (SELECT 1 FROM kb.work WHERE corpus_key = OLD.corpus_key) THEN
        RAISE EXCEPTION 'citata: corpus % holds works; its key, splitter and rules for what is live are fixed',
            OLD.corpus_key USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER corpus_guard_update BEFORE UPDATE ON kb.corpus
    FOR EACH ROW EXECUTE FUNCTION kb.guard_corpus_update();

-- A corpus's first work and a change of its rules must not pass each other unseen: the guard above sees only
-- committed works, and the foreign key's lock does not wait for an update of the corpus's other columns. This one does.
CREATE FUNCTION kb.lock_corpus_for_work() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM kb.corpus WHERE corpus_key = NEW.corpus_key FOR SHARE;
    RETURN NEW;
END $$;
CREATE TRIGGER work_locks_corpus BEFORE INSERT ON kb.work
    FOR EACH ROW EXECUTE FUNCTION kb.lock_corpus_for_work();

-- Text can only be added while the version is unconfirmed.
CREATE FUNCTION kb.guard_provision_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (SELECT confirmed_at IS NOT NULL FROM kb.version WHERE version_id = NEW.version_id FOR SHARE) THEN
        RAISE EXCEPTION 'citata: version % is confirmed; its text is fixed', NEW.version_id
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER provision_only_before_confirmation BEFORE INSERT ON kb.provision
    FOR EACH ROW EXECUTE FUNCTION kb.guard_provision_insert();

CREATE FUNCTION kb.guard_asset_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (SELECT v.confirmed_at IS NOT NULL FROM kb.provision p JOIN kb.version v USING (version_id)
         WHERE p.provision_id = NEW.provision_id) THEN
        RAISE EXCEPTION 'citata: the version of provision % is confirmed; its content is fixed', NEW.provision_id
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER asset_only_before_confirmation BEFORE INSERT ON kb.asset
    FOR EACH ROW EXECUTE FUNCTION kb.guard_asset_insert();

CREATE FUNCTION kb.guard_version_update() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    dated boolean;
BEGIN
    -- Identity and source never change.
    IF (NEW.work_id, NEW.version_date, NEW.source_hash, NEW.source_type, NEW.retrieved_at, NEW.created_at,
        NEW.loaded_by)
       IS DISTINCT FROM (OLD.work_id, OLD.version_date, OLD.source_hash, OLD.source_type, OLD.retrieved_at,
                         OLD.created_at, OLD.loaded_by)
       OR NEW.source_url IS DISTINCT FROM OLD.source_url THEN
        RAISE EXCEPTION 'citata: the identity and source of version % cannot change', OLD.version_id
            USING ERRCODE = 'restrict_violation';
    END IF;

    IF OLD.confirmed_at IS NULL THEN
        IF NEW.confirmed_at IS NOT NULL THEN                    -- being confirmed now
            SELECT c.has_effective_dates INTO dated
              FROM kb.work w JOIN kb.corpus c USING (corpus_key) WHERE w.work_id = NEW.work_id;
            IF dated AND NEW.effective_from IS NULL THEN
                RAISE EXCEPTION 'citata: version % needs an effective date before it is confirmed', OLD.version_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM kb.provision WHERE version_id = OLD.version_id) THEN
                RAISE EXCEPTION 'citata: version % has no provisions to confirm', OLD.version_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END IF;
        RETURN NEW;                                             -- unconfirmed: dates, title and number may change
    END IF;

    -- Confirmed: the only change left is to record its end, once.
    IF (NEW.confirmed_by, NEW.confirmed_at, NEW.title, NEW.doc_number)
       IS DISTINCT FROM (OLD.confirmed_by, OLD.confirmed_at, OLD.title, OLD.doc_number)
       OR NEW.promulgated_on IS DISTINCT FROM OLD.promulgated_on
       OR NEW.effective_from IS DISTINCT FROM OLD.effective_from
       OR NEW.replaces_version_id IS DISTINCT FROM OLD.replaces_version_id
       OR (OLD.effective_to IS NOT NULL
           AND (NEW.effective_to IS DISTINCT FROM OLD.effective_to OR NEW.end_reason IS DISTINCT FROM OLD.end_reason)) THEN
        RAISE EXCEPTION 'citata: version % is confirmed; only its end can be recorded, once', OLD.version_id
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER version_guard_update BEFORE UPDATE ON kb.version
    FOR EACH ROW EXECUTE FUNCTION kb.guard_version_update();

-- ---------------------------------------------------------------------------------------------------------
-- What readers see
-- ---------------------------------------------------------------------------------------------------------
-- A version is live once confirmed, or at once in a corpus that needs no confirmation.
CREATE VIEW kb.v_version_live AS
SELECT v.*, w.corpus_key, w.cite_key
  FROM kb.version v
  JOIN kb.work w USING (work_id)
  JOIN kb.corpus c USING (corpus_key)
 WHERE v.confirmed_at IS NOT NULL OR NOT c.needs_confirmation;

-- The version of each work in force on a day: live, and within its dates. In a corpus without effective dates
-- every version counts (the latest wins below). In a dated corpus, a version loaded without a start date counts
-- from its own version date, never before it was issued. Where more than one qualifies, the latest wins: in a
-- corpus without dates or without confirmation nothing ends the version a new one replaces, and confirmed dated
-- versions cannot overlap anyway (version_no_overlap).
CREATE FUNCTION kb.versions_on(as_of date) RETURNS SETOF kb.v_version_live
LANGUAGE sql STABLE AS $$
    SELECT DISTINCT ON (v.work_id) v.*
      FROM kb.v_version_live v
      JOIN kb.corpus c USING (corpus_key)
     WHERE (NOT c.has_effective_dates OR coalesce(v.effective_from, v.version_date) <= as_of)
       AND (v.effective_to IS NULL OR as_of < v.effective_to)
     ORDER BY v.work_id, v.version_date DESC
$$;

-- The provisions in force on a day, each with its citation key.
CREATE FUNCTION kb.provisions_on(as_of date)
RETURNS TABLE (provision_id bigint, citation text, corpus_key text, version_id bigint, path text,
               heading_path text, body text)
LANGUAGE sql STABLE AS $$
    SELECT p.provision_id,
           v.cite_key || '@' || to_char(v.version_date, 'YYYY-MM-DD') || '#' || p.path,
           v.corpus_key, v.version_id, p.path, p.heading_path, p.body
      FROM kb.provision p
      JOIN kb.versions_on(as_of) v USING (version_id)
$$;
