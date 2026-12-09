-- ============================================================================
-- Aloelite schema, PostgreSQL dialect (PostgreSQL 14 or later)
--
-- The same tables, guards, touch triggers and views as schema.sql, which is
-- the reference and carries the reasoning behind each object and the
-- requirement ids. This file only says what PostgreSQL needs said
-- differently. A change to one schema file is a change to every one
-- (tests/test_schema_parity.py compares their tables, columns and views).
--
-- Mapping, decided once:
--   TEXT    -> text COLLATE "C"   byte order, as SQLite's BINARY: ids sort and
--                                 names compare the same on every backend
--   INTEGER -> bigint             nanosecond timestamps do not fit an int4
--   BLOB    -> bytea
--   node.metadata (JSONB blob) -> jsonb
--   0/1 flags stay integers, and a view's computed flag is cast to one, so a
--   row reads the same through every backend.
--
-- How it is installed (aloelite/backends/postgres.py): the whole script runs
-- in one transaction, under the store's write lock, when the store is new or
-- this file has changed since the store last ran it. So every statement here
-- must be safe to run again over an existing store: tables and indexes are
-- IF NOT EXISTS, functions and triggers are OR REPLACE, and views are dropped
-- and created again. The schema era and this file's hash live in
-- aloelite_meta, which the backend owns.
--
-- Unqualified names resolve in the connection's search_path, so one database
-- can hold several stores, one per schema.
-- ============================================================================

-- ----------------------------------------------------------------------------
-- Base tables
-- ----------------------------------------------------------------------------

-- node.volume_id's foreign key is added after volume exists (below): the two
-- tables reference each other.
CREATE TABLE IF NOT EXISTS node (
  node_id     text   COLLATE "C" PRIMARY KEY,
  type        text   COLLATE "C" NOT NULL,     -- NODE-2, by node_guard_type
  name        text   COLLATE "C" NOT NULL,
  created_at  bigint NOT NULL,
  modified_at bigint,
  volume_id   text   COLLATE "C",
  metadata    jsonb,
  uid         bigint,
  gid         bigint,
  mode        bigint,
  atime       bigint,
  ctime       bigint
);

CREATE TABLE IF NOT EXISTS content (
  node_id        text   COLLATE "C" PRIMARY KEY REFERENCES node (node_id) ON DELETE CASCADE,
  version        bigint NOT NULL DEFAULT 0,
  size           bigint NOT NULL DEFAULT 0,
  content_hash   bytea,
  retention_keep bigint
);

CREATE TABLE IF NOT EXISTS content_chunk (
  chunk_hash text   COLLATE "C" PRIMARY KEY,
  data       bytea  NOT NULL,
  length     bigint NOT NULL,
  N_c        bytea  NOT NULL,
  enc_tag    bytea  NOT NULL
);

CREATE TABLE IF NOT EXISTS content_version (
  content_id  text   COLLATE "C" NOT NULL REFERENCES node (node_id) ON DELETE CASCADE,
  version     bigint NOT NULL,
  chunk_index bigint NOT NULL,
  chunk_hash  text   COLLATE "C" NOT NULL REFERENCES content_chunk (chunk_hash),
  proof       bytea,
  PRIMARY KEY (content_id, version, chunk_index)
);

CREATE INDEX IF NOT EXISTS content_version_chunk ON content_version (chunk_hash);

CREATE INDEX IF NOT EXISTS content_version_position
  ON content_version (content_id, chunk_index, version);

CREATE TABLE IF NOT EXISTS content_commit (
  content_id text   COLLATE "C" NOT NULL REFERENCES node (node_id) ON DELETE CASCADE,
  version    bigint NOT NULL,
  size       bigint NOT NULL,
  chunks     bigint NOT NULL,
  PRIMARY KEY (content_id, version)
);

CREATE TABLE IF NOT EXISTS volume (
  volume_id    text   COLLATE "C" PRIMARY KEY,
  root_node_id text   COLLATE "C" UNIQUE REFERENCES node (node_id),
  name         text   COLLATE "C",
  created_at   bigint NOT NULL,
  api_version  bigint NOT NULL DEFAULT 1,
  chunk_size   bigint NOT NULL DEFAULT 1048576,
  wm_ts        bigint NOT NULL DEFAULT 0,
  wm_seq       bigint NOT NULL DEFAULT 0,
  enc_mode     text   COLLATE "C" NOT NULL DEFAULT 'none'
                      CHECK (enc_mode IN ('none', 'convergent', 'random')),
  wrapped_key  bytea,
  wrap_nonce   bytea,
  retention_keep      bigint CHECK (retention_keep IS NULL OR retention_keep >= 1),
  retention_on_delete bigint NOT NULL DEFAULT 1 CHECK (retention_on_delete >= -1)
);

-- ADD CONSTRAINT has no IF NOT EXISTS.
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'node_volume_id_fkey' AND conrelid = 'node'::regclass
  ) THEN
    ALTER TABLE node ADD CONSTRAINT node_volume_id_fkey
      FOREIGN KEY (volume_id) REFERENCES volume (volume_id);
  END IF;
END
$$;

CREATE TABLE IF NOT EXISTS edge (
  edge_id   text   COLLATE "C" PRIMARY KEY,
  from_id   text   COLLATE "C" NOT NULL REFERENCES node (node_id),
  to_id     text   COLLATE "C" NOT NULL REFERENCES node (node_id),
  volume_id text   COLLATE "C" NOT NULL REFERENCES volume (volume_id),
  archived  bigint NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
  name      text   COLLATE "C"              -- never null, by edge_guard
);

CREATE TABLE IF NOT EXISTS mount (
  mount_id    text   COLLATE "C" PRIMARY KEY,
  volume_id   text   COLLATE "C" NOT NULL REFERENCES volume (volume_id),
  mount_point text   COLLATE "C" NOT NULL REFERENCES node (node_id),
  state       text   COLLATE "C" NOT NULL DEFAULT 'new'
                     CHECK (state IN ('new', 'active', 'unmounted')),
  expires_at  bigint,
  created_at  bigint NOT NULL,
  N_m         bytea  NOT NULL,
  access      text   COLLATE "C" NOT NULL DEFAULT 'rw',   -- by mount_guard_access
  principal   text   COLLATE "C",
  holder      text   COLLATE "C"
);

CREATE TABLE IF NOT EXISTS lock (
  lock_id     text   COLLATE "C" PRIMARY KEY,
  mount_id    text   COLLATE "C" NOT NULL REFERENCES mount (mount_id) ON DELETE CASCADE,
  node_id     text   COLLATE "C" NOT NULL REFERENCES node (node_id),
  read_count  bigint NOT NULL DEFAULT 0,
  write_count bigint NOT NULL DEFAULT 0,
  expires_at  bigint,
  created_at  bigint NOT NULL
);

CREATE TABLE IF NOT EXISTS xattr (
  node_id text  COLLATE "C" NOT NULL REFERENCES node (node_id) ON DELETE CASCADE,
  name    text  COLLATE "C" NOT NULL,
  value   bytea NOT NULL,
  PRIMARY KEY (node_id, name)
);

-- era 6. The key record's second copy and its log (schema.sql says why
-- neither has a foreign key).
CREATE TABLE IF NOT EXISTS volume_key (
  volume_id    text   COLLATE "C" PRIMARY KEY,
  root_node_id text   COLLATE "C" NOT NULL,
  enc_mode     text   COLLATE "C" NOT NULL CHECK (enc_mode IN ('convergent', 'random')),
  wrapped_key  bytea  NOT NULL CHECK (length(wrapped_key) = 48),
  wrap_nonce   bytea  NOT NULL CHECK (length(wrap_nonce) = 12),
  digest       bytea  NOT NULL CHECK (length(digest) = 32)
);

CREATE TABLE IF NOT EXISTS key_event (
  event_id   text   COLLATE "C" PRIMARY KEY,
  volume_id  text   COLLATE "C" NOT NULL,
  created_at bigint NOT NULL,
  op         text   COLLATE "C" NOT NULL
                    CHECK (op IN ('create', 'change_pin', 'adopt', 'restore')),
  actor      text   COLLATE "C",
  digest     bytea  NOT NULL
);

-- ----------------------------------------------------------------------------
-- Indexes
-- ----------------------------------------------------------------------------

CREATE INDEX IF NOT EXISTS edge_from_active ON edge (from_id) WHERE archived = 0;
CREATE INDEX IF NOT EXISTS edge_from_name   ON edge (from_id, name, to_id) WHERE archived = 0;
CREATE INDEX IF NOT EXISTS edge_to_active   ON edge (to_id)   WHERE archived = 0;
CREATE INDEX IF NOT EXISTS edge_to_any      ON edge (to_id);
CREATE INDEX IF NOT EXISTS edge_volume      ON edge (volume_id);
CREATE INDEX IF NOT EXISTS key_event_volume ON key_event (volume_id, created_at);
CREATE INDEX IF NOT EXISTS lock_mount       ON lock (mount_id);
-- PostgreSQL does not index a foreign key's referencing side by itself, and
-- deleting a node or a chunk then scans these tables.
CREATE INDEX IF NOT EXISTS node_volume      ON node (volume_id);
CREATE INDEX IF NOT EXISTS edge_from_any    ON edge (from_id);
CREATE INDEX IF NOT EXISTS lock_node        ON lock (node_id);
CREATE INDEX IF NOT EXISTS mount_volume     ON mount (volume_id);
CREATE INDEX IF NOT EXISTS mount_point_node ON mount (mount_point);

-- ----------------------------------------------------------------------------
-- The clock: nanoseconds since the unix epoch, as schema.sql's
-- cast(unixepoch('subsec') * 1000000000 AS INTEGER). clock_timestamp() and
-- not now(): now() stands still for a whole transaction.
-- ----------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION aloelite_now_ns() RETURNS bigint
LANGUAGE sql VOLATILE AS $$
  SELECT (extract(epoch FROM clock_timestamp()) * 1000000000)::bigint
$$;

-- ----------------------------------------------------------------------------
-- Guard triggers: refuse-only. Each raises the message schema.sql raises, as
-- an integrity constraint violation (SQLSTATE 23000), which is what SQLite's
-- RAISE(ABORT, ...) is to a driver. A trigger's WHEN cannot hold a subquery
-- here, so the conditions live in the function bodies.
-- ----------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION aloelite_node_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.type NOT IN ('container', 'entry', 'symlink', 'fifo', 'socket') THEN
    RAISE EXCEPTION 'NODE-2: unknown node type' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER node_guard_type
BEFORE INSERT OR UPDATE OF type ON node
FOR EACH ROW EXECUTE FUNCTION aloelite_node_guard();

-- edge_guard_from_type, edge_guard_name, edge_guard_single_parent and
-- edge_guard_volume of schema.sql, in that order.
CREATE OR REPLACE FUNCTION aloelite_edge_guard_insert() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  from_type   text;
  from_volume text;
  to_type     text;
  to_volume   text;
BEGIN
  SELECT type, volume_id INTO from_type, from_volume FROM node WHERE node_id = NEW.from_id;
  SELECT type, volume_id INTO to_type,   to_volume   FROM node WHERE node_id = NEW.to_id;
  IF from_type <> 'container' THEN
    RAISE EXCEPTION 'EDGE-4: edge.from_id must reference a container' USING ERRCODE = '23000';
  END IF;
  IF NEW.name IS NULL THEN
    RAISE EXCEPTION 'D-5: edge.name must be set (era 3: no null placement names)'
      USING ERRCODE = '23000';
  END IF;
  IF NEW.archived = 0 AND to_type = 'container'
     AND EXISTS (SELECT 1 FROM edge WHERE to_id = NEW.to_id AND archived = 0) THEN
    RAISE EXCEPTION 'PI-1: container already has an active placement' USING ERRCODE = '23000';
  END IF;
  IF (from_volume IS NOT NULL AND from_volume <> NEW.volume_id)
     OR (to_volume IS NOT NULL AND to_volume <> NEW.volume_id) THEN
    RAISE EXCEPTION 'PI-6: edge.volume_id must match its endpoints'' volume'
      USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER edge_guard_insert
BEFORE INSERT ON edge
FOR EACH ROW EXECUTE FUNCTION aloelite_edge_guard_insert();

CREATE OR REPLACE FUNCTION aloelite_edge_guard_unarchive() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF (SELECT type FROM node WHERE node_id = NEW.to_id) = 'container'
     AND EXISTS (SELECT 1 FROM edge
                 WHERE to_id = NEW.to_id AND archived = 0
                   AND edge_id <> NEW.edge_id) THEN
    RAISE EXCEPTION 'PI-1: container already has an active placement' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER edge_guard_single_parent_upd
BEFORE UPDATE OF archived ON edge
FOR EACH ROW WHEN (NEW.archived = 0 AND OLD.archived = 1)
EXECUTE FUNCTION aloelite_edge_guard_unarchive();

CREATE OR REPLACE FUNCTION aloelite_mount_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.access NOT IN ('ro', 'rw') THEN
    RAISE EXCEPTION 'ACC: unknown mount access mode' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER mount_guard_access
BEFORE INSERT OR UPDATE OF access ON mount
FOR EACH ROW EXECUTE FUNCTION aloelite_mount_guard();

-- volume_guard_id and volume_guard_key of schema.sql, in one function.
CREATE OR REPLACE FUNCTION aloelite_volume_guard_key() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.volume_id IS DISTINCT FROM OLD.volume_id THEN
    RAISE EXCEPTION 'key record: a volume_id never changes' USING ERRCODE = '23000';
  END IF;
  IF (NEW.enc_mode IS DISTINCT FROM OLD.enc_mode
      OR NEW.wrapped_key IS DISTINCT FROM OLD.wrapped_key
      OR NEW.wrap_nonce IS DISTINCT FROM OLD.wrap_nonce
      OR (OLD.root_node_id IS NOT NULL AND NEW.root_node_id IS NOT NULL
          AND NEW.root_node_id <> OLD.root_node_id))
     AND NOT EXISTS (SELECT 1 FROM volume_key k
                     WHERE k.volume_id = NEW.volume_id
                       AND k.root_node_id = NEW.root_node_id
                       AND k.enc_mode = NEW.enc_mode
                       AND k.wrapped_key = NEW.wrapped_key
                       AND k.wrap_nonce = NEW.wrap_nonce) THEN
    RAISE EXCEPTION 'key record: the volume row must match its volume_key copy'
      USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER volume_guard_key
BEFORE UPDATE OF volume_id, root_node_id, enc_mode, wrapped_key, wrap_nonce ON volume
FOR EACH ROW EXECUTE FUNCTION aloelite_volume_guard_key();

-- ----------------------------------------------------------------------------
-- Touch triggers and the commit record: these do work, the same work as in
-- schema.sql.
-- ----------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION aloelite_touch_modified() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  now_ns bigint := aloelite_now_ns();
BEGIN
  UPDATE node SET modified_at = now_ns, ctime = now_ns WHERE node_id = NEW.node_id;
  RETURN NULL;
END
$$;

CREATE OR REPLACE TRIGGER node_touch_content
AFTER UPDATE OF version, content_hash ON content
FOR EACH ROW EXECUTE FUNCTION aloelite_touch_modified();

CREATE OR REPLACE TRIGGER node_touch_name
AFTER UPDATE OF name ON node
FOR EACH ROW WHEN (NEW.name <> OLD.name)
EXECUTE FUNCTION aloelite_touch_modified();

-- Two functions, not one with a CASE over NEW: plpgsql resolves every NEW.x
-- it meets, and an edge row has no node_id.
CREATE OR REPLACE FUNCTION aloelite_touch_ctime_node() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  UPDATE node SET ctime = aloelite_now_ns() WHERE node_id = NEW.node_id;
  RETURN NULL;
END
$$;

CREATE OR REPLACE FUNCTION aloelite_touch_ctime_edge() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  UPDATE node SET ctime = aloelite_now_ns() WHERE node_id = NEW.to_id;
  RETURN NULL;
END
$$;

CREATE OR REPLACE TRIGGER node_touch_owner
AFTER UPDATE OF uid, gid, mode ON node
FOR EACH ROW EXECUTE FUNCTION aloelite_touch_ctime_node();

CREATE OR REPLACE TRIGGER edge_touch_ctime
AFTER INSERT ON edge
FOR EACH ROW WHEN (NEW.archived = 0)
EXECUTE FUNCTION aloelite_touch_ctime_edge();

CREATE OR REPLACE TRIGGER edge_touch_ctime_arch
AFTER UPDATE OF archived ON edge
FOR EACH ROW WHEN (NEW.archived <> OLD.archived)
EXECUTE FUNCTION aloelite_touch_ctime_edge();

-- An entry outside any volume has no chunk size: `chunks` is then NULL and
-- its NOT NULL refuses the commit, as in schema.sql.
CREATE OR REPLACE FUNCTION aloelite_content_commit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO content_commit (content_id, version, size, chunks)
  VALUES (NEW.node_id, NEW.version, NEW.size, (
    SELECT (NEW.size + v.chunk_size - 1) / v.chunk_size
    FROM node n JOIN volume v ON v.volume_id = n.volume_id
    WHERE n.node_id = NEW.node_id))
  ON CONFLICT (content_id, version)
  DO UPDATE SET size = excluded.size, chunks = excluded.chunks;
  RETURN NULL;
END
$$;

CREATE OR REPLACE TRIGGER content_commit_insert
AFTER INSERT ON content
FOR EACH ROW WHEN (NEW.version > 0)
EXECUTE FUNCTION aloelite_content_commit();

CREATE OR REPLACE TRIGGER content_commit_update
AFTER UPDATE OF version, size ON content
FOR EACH ROW WHEN (NEW.version > 0)
EXECUTE FUNCTION aloelite_content_commit();

-- ----------------------------------------------------------------------------
-- Views. Dropped together and created again, in dependency order: a view
-- must exist before another names it, and CREATE OR REPLACE VIEW refuses a
-- view whose columns changed.
-- ----------------------------------------------------------------------------

DROP VIEW IF EXISTS
  health_anomaly, mount_lock, prunable_lock, purgeable_node, valid_lock,
  valid_mount, retained_version, retention_floor, effective_retention,
  detached_node, volatile_node, directory_listing, subtree, node_ancestor,
  node_parent, active_edge
  CASCADE;

CREATE VIEW active_edge AS
  SELECT * FROM edge WHERE archived = 0;

CREATE VIEW node_parent AS
  SELECT to_id AS node_id, from_id AS parent_id, volume_id, edge_id
  FROM active_edge;

CREATE VIEW node_ancestor AS
  WITH RECURSIVE walk (node_id, ancestor_id, depth) AS (
    SELECT node_id, parent_id, 1 FROM node_parent
    UNION ALL
    SELECT w.node_id, np.parent_id, w.depth + 1
    FROM walk w JOIN node_parent np ON np.node_id = w.ancestor_id
    WHERE w.depth < 256
  )
  SELECT * FROM walk;

CREATE VIEW subtree AS
  WITH RECURSIVE walk (root_id, node_id, parent_id, edge_id, depth) AS (
    SELECT n.node_id, n.node_id, NULL::text COLLATE "C", NULL::text COLLATE "C", 0
    FROM node n
    UNION ALL
    SELECT w.root_id, np.node_id, np.parent_id, np.edge_id, w.depth + 1
    FROM walk w JOIN node_parent np ON np.parent_id = w.node_id
    WHERE w.depth < 256
  )
  SELECT * FROM walk
  ORDER BY root_id, depth, edge_id NULLS FIRST, node_id;

CREATE VIEW directory_listing AS
  SELECT
    container_id,
    node_id,
    name,
    type,
    edge_id,
    (node_id = win_max)::int AS visible
  FROM (
    SELECT
      ae.from_id AS container_id,
      n.node_id,
      ae.name AS name,
      n.type,
      ae.edge_id,
      max(n.node_id) OVER (
        PARTITION BY ae.from_id, ae.name
      ) AS win_max
    FROM active_edge ae JOIN node n ON n.node_id = ae.to_id
  ) placed
  ORDER BY container_id, edge_id, node_id;

CREATE VIEW volatile_node AS
  SELECT n.node_id
  FROM node n
  WHERE NOT EXISTS (SELECT 1 FROM edge   e WHERE e.to_id        = n.node_id)
    AND NOT EXISTS (SELECT 1 FROM volume v WHERE v.root_node_id = n.node_id);

CREATE VIEW detached_node AS
  SELECT n.node_id
  FROM node n
  WHERE EXISTS     (SELECT 1 FROM edge e WHERE e.to_id = n.node_id AND e.archived = 1)
    AND NOT EXISTS (SELECT 1 FROM active_edge ae WHERE ae.to_id = n.node_id)
    AND NOT EXISTS (SELECT 1 FROM volume v WHERE v.root_node_id = n.node_id);

-- greatest() skips a NULL where SQLite's two-argument max() returns it, and
-- "no policy" must stay NULL: hence the inner CASE.
CREATE VIEW effective_retention AS
  SELECT
    c.node_id,
    c.version AS committed,
    CASE
      WHEN EXISTS (SELECT 1 FROM active_edge ae WHERE ae.to_id = c.node_id)
        OR EXISTS (SELECT 1 FROM volume r WHERE r.root_node_id = c.node_id)
        THEN CASE
               WHEN coalesce(c.retention_keep, v.retention_keep) IS NULL THEN NULL
               ELSE greatest(coalesce(c.retention_keep, v.retention_keep), 1)
             END
      ELSE nullif(v.retention_on_delete, -1)
    END AS keep
  FROM content c
  JOIN node   n ON n.node_id   = c.node_id
  JOIN volume v ON v.volume_id = n.volume_id;

CREATE VIEW retention_floor AS
  SELECT
    er.node_id AS content_id,
    er.committed,
    CASE WHEN er.keep IS NULL THEN 0 ELSE coalesce(r.version, 0) END AS floor
  FROM effective_retention er
  LEFT JOIN (
    SELECT content_id, version,
           row_number() OVER (
             PARTITION BY content_id ORDER BY version DESC
           ) AS rnk
    FROM content_commit
  ) r ON r.content_id = er.node_id AND r.rnk = er.keep
  WHERE er.keep IS NULL OR er.keep > 0;

CREATE VIEW retained_version AS
  SELECT k.content_id, k.version
  FROM retention_floor f
  JOIN content_commit k
    ON k.content_id = f.content_id
   AND k.version >= f.floor AND k.version <= f.committed;

CREATE VIEW valid_mount AS
  SELECT * FROM mount
  WHERE state <> 'unmounted'
    AND (expires_at IS NULL OR expires_at > aloelite_now_ns());

CREATE VIEW valid_lock AS
  SELECT l.*
  FROM lock l JOIN valid_mount vm ON vm.mount_id = l.mount_id
  WHERE l.expires_at IS NULL OR l.expires_at > aloelite_now_ns();

CREATE VIEW purgeable_node AS
  SELECT d.node_id
  FROM detached_node d
  JOIN node   n ON n.node_id   = d.node_id
  JOIN volume v ON v.volume_id = n.volume_id
  WHERE v.retention_on_delete = 0
    AND NOT EXISTS (SELECT 1 FROM active_edge ae WHERE ae.from_id = d.node_id)
    AND d.node_id NOT IN (SELECT node_id FROM valid_lock);

CREATE VIEW prunable_lock AS
  SELECT l.* FROM lock l
  WHERE l.lock_id NOT IN (SELECT lock_id FROM valid_lock);

CREATE VIEW mount_lock AS
  SELECT
    l.lock_id, l.mount_id, l.node_id,
    l.expires_at AS lock_expires,
    m.state      AS mount_state,
    m.expires_at AS mount_expires,
    (m.state <> 'unmounted'
     AND (m.expires_at IS NULL OR m.expires_at > aloelite_now_ns())
     AND (l.expires_at IS NULL OR l.expires_at > aloelite_now_ns())
    )::int AS valid
  FROM lock l JOIN mount m ON m.mount_id = l.mount_id;

CREATE VIEW health_anomaly AS
  SELECT 'edge_volume_mismatch' AS kind, e.edge_id AS id
  FROM edge e
  JOIN node f ON f.node_id = e.from_id
  JOIN node t ON t.node_id = e.to_id
  WHERE (f.volume_id IS NOT NULL AND f.volume_id <> e.volume_id)
     OR (t.volume_id IS NOT NULL AND t.volume_id <> e.volume_id)
  UNION ALL
  SELECT 'node_without_volume', n.node_id
  FROM node n
  WHERE n.volume_id IS NULL
    AND EXISTS (SELECT 1 FROM edge e WHERE e.to_id = n.node_id)
  UNION ALL
  SELECT 'volume_without_root', v.volume_id
  FROM volume v
  WHERE v.root_node_id IS NULL
     OR NOT EXISTS (SELECT 1 FROM node n WHERE n.node_id = v.root_node_id)
  UNION ALL
  SELECT 'key_record_damaged', v.volume_id
  FROM volume v LEFT JOIN volume_key k ON k.volume_id = v.volume_id
  WHERE (v.enc_mode = 'none'
         AND (v.wrapped_key IS NOT NULL OR v.wrap_nonce IS NOT NULL
              OR k.volume_id IS NOT NULL))
     OR (v.enc_mode <> 'none'
         AND (v.wrapped_key IS NULL OR v.wrap_nonce IS NULL
              OR length(v.wrapped_key) <> 48 OR length(v.wrap_nonce) <> 12
              OR (k.volume_id IS NOT NULL
                  AND (v.root_node_id IS NULL
                       OR k.root_node_id <> v.root_node_id
                       OR k.enc_mode <> v.enc_mode
                       OR k.wrapped_key <> v.wrapped_key
                       OR k.wrap_nonce <> v.wrap_nonce))))
  UNION ALL
  SELECT 'cycle', a.node_id
  FROM node_ancestor a
  WHERE a.node_id = a.ancestor_id;
