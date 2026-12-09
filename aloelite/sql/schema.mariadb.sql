-- ============================================================================
-- Aloelite schema, MariaDB dialect (MariaDB 10.6 or later, InnoDB)
--
-- The same tables, guards, touch triggers and views as schema.sql, which is
-- the reference and carries the reasoning behind each object and the
-- requirement ids. This file only says what MariaDB needs said differently.
-- A change to one schema file is a change to every one
-- (tests/test_schema_parity.py compares their tables, columns and views).
--
-- Mapping, decided once:
--   TEXT    -> varchar(n) utf8mb4_nopad_bin   byte order and no trailing-space
--                                 padding, as SQLite's BINARY: ids sort and
--                                 names compare the same on every backend.
--                                 The table default supplies the collation.
--                                 An id is at most 64 characters (a uuid7 is
--                                 36, a chunk hash 64) and a name at most 255:
--                                 a key column needs a length here.
--   INTEGER -> bigint
--   BLOB    -> longblob           a chunk can be larger than a blob's 64 KiB
--   node.metadata (JSONB blob) -> json
--
-- How it is installed (aloelite/backends/mariadb.py): statement by statement,
-- under the store's write lock, when the store is new or this file has
-- changed since the store last ran it. MariaDB commits at every DDL
-- statement, so an install can stop half way; every statement here is
-- therefore safe to run again over an existing store (IF NOT EXISTS, OR
-- REPLACE), and the store is stamped only after the last one. The schema era
-- and this file's hash live in aloelite_meta, which the backend owns.
--
-- The store is the connection's database: one store per database.
--
-- Session settings the script and every statement rely on, set by the
-- backend: sql_mode with PIPES_AS_CONCAT and NO_BACKSLASH_ESCAPES, and
-- connection collation utf8mb4_nopad_bin (a view keeps the collation it was
-- created under). To run this file by hand, set them first.
--
-- `lock` is a reserved word here and is written quoted.
--
-- The clock is written out where it is read, as
--   CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED)
-- nanoseconds since the unix epoch at microsecond resolution. SYSDATE and
-- not NOW: NOW stands still for a whole statement. Not a stored function:
-- creating one needs a privilege a store's owner often lacks.
-- ============================================================================

-- ----------------------------------------------------------------------------
-- Base tables
-- ----------------------------------------------------------------------------

-- node.volume_id's foreign key is added after volume exists (below): the two
-- tables reference each other.
CREATE TABLE IF NOT EXISTS node (
  node_id     varchar(64)  PRIMARY KEY,
  type        varchar(16)  NOT NULL,           -- NODE-2, by node_guard_type
  name        varchar(255) NOT NULL,
  created_at  bigint NOT NULL,
  modified_at bigint,
  volume_id   varchar(64),
  metadata    json,
  uid         bigint,
  gid         bigint,
  mode        bigint,
  atime       bigint,
  ctime       bigint
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS content (
  node_id        varchar(64) PRIMARY KEY,
  version        bigint NOT NULL DEFAULT 0,
  size           bigint NOT NULL DEFAULT 0,
  content_hash   longblob,
  retention_keep bigint,
  FOREIGN KEY (node_id) REFERENCES node (node_id) ON DELETE CASCADE
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS content_chunk (
  chunk_hash varchar(64) PRIMARY KEY,
  data       longblob NOT NULL,
  length     bigint   NOT NULL,
  N_c        longblob NOT NULL,
  enc_tag    longblob NOT NULL
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS content_version (
  content_id  varchar(64) NOT NULL,
  version     bigint      NOT NULL,
  chunk_index bigint      NOT NULL,
  chunk_hash  varchar(64) NOT NULL,
  proof       longblob,
  PRIMARY KEY (content_id, version, chunk_index),
  FOREIGN KEY (content_id) REFERENCES node (node_id) ON DELETE CASCADE,
  FOREIGN KEY (chunk_hash) REFERENCES content_chunk (chunk_hash)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

CREATE INDEX IF NOT EXISTS content_version_chunk ON content_version (chunk_hash);

CREATE INDEX IF NOT EXISTS content_version_position
  ON content_version (content_id, chunk_index, version);

CREATE TABLE IF NOT EXISTS content_commit (
  content_id varchar(64) NOT NULL,
  version    bigint NOT NULL,
  size       bigint NOT NULL,
  chunks     bigint NOT NULL,
  PRIMARY KEY (content_id, version),
  FOREIGN KEY (content_id) REFERENCES node (node_id) ON DELETE CASCADE
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS volume (
  volume_id    varchar(64) PRIMARY KEY,
  root_node_id varchar(64) UNIQUE,
  name         varchar(255),
  created_at   bigint NOT NULL,
  api_version  bigint NOT NULL DEFAULT 1,
  chunk_size   bigint NOT NULL DEFAULT 1048576,
  wm_ts        bigint NOT NULL DEFAULT 0,
  wm_seq       bigint NOT NULL DEFAULT 0,
  enc_mode     varchar(16) NOT NULL DEFAULT 'none'
                      CHECK (enc_mode IN ('none', 'convergent', 'random')),
  wrapped_key  longblob,
  wrap_nonce   longblob,
  retention_keep      bigint CHECK (retention_keep IS NULL OR retention_keep >= 1),
  retention_on_delete bigint NOT NULL DEFAULT 1 CHECK (retention_on_delete >= -1),
  FOREIGN KEY (root_node_id) REFERENCES node (node_id)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

ALTER TABLE node ADD CONSTRAINT node_volume_id_fkey
  FOREIGN KEY IF NOT EXISTS (volume_id) REFERENCES volume (volume_id);

CREATE TABLE IF NOT EXISTS edge (
  edge_id   varchar(64) PRIMARY KEY,
  from_id   varchar(64) NOT NULL,
  to_id     varchar(64) NOT NULL,
  volume_id varchar(64) NOT NULL,
  archived  bigint NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
  name      varchar(255),                   -- never null, by edge_guard
  FOREIGN KEY (from_id)   REFERENCES node (node_id),
  FOREIGN KEY (to_id)     REFERENCES node (node_id),
  FOREIGN KEY (volume_id) REFERENCES volume (volume_id)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS mount (
  mount_id    varchar(64) PRIMARY KEY,
  volume_id   varchar(64) NOT NULL,
  mount_point varchar(64) NOT NULL,
  state       varchar(16) NOT NULL DEFAULT 'new'
                     CHECK (state IN ('new', 'active', 'unmounted')),
  expires_at  bigint,
  created_at  bigint NOT NULL,
  N_m         longblob NOT NULL,
  access      varchar(16) NOT NULL DEFAULT 'rw',          -- by mount_guard_access
  principal   varchar(255),
  holder      varchar(255),
  FOREIGN KEY (volume_id)   REFERENCES volume (volume_id),
  FOREIGN KEY (mount_point) REFERENCES node (node_id)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS `lock` (
  lock_id     varchar(64) PRIMARY KEY,
  mount_id    varchar(64) NOT NULL,
  node_id     varchar(64) NOT NULL,
  read_count  bigint NOT NULL DEFAULT 0,
  write_count bigint NOT NULL DEFAULT 0,
  expires_at  bigint,
  created_at  bigint NOT NULL,
  FOREIGN KEY (mount_id) REFERENCES mount (mount_id) ON DELETE CASCADE,
  FOREIGN KEY (node_id)  REFERENCES node (node_id)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS xattr (
  node_id varchar(64)  NOT NULL,
  name    varchar(255) NOT NULL,
  value   longblob     NOT NULL,
  PRIMARY KEY (node_id, name),
  FOREIGN KEY (node_id) REFERENCES node (node_id) ON DELETE CASCADE
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

-- era 6. The key record's second copy and its log (schema.sql says why
-- neither has a foreign key).
CREATE TABLE IF NOT EXISTS volume_key (
  volume_id    varchar(64) PRIMARY KEY,
  root_node_id varchar(64) NOT NULL,
  enc_mode     varchar(16) NOT NULL CHECK (enc_mode IN ('convergent', 'random')),
  wrapped_key  longblob NOT NULL CHECK (length(wrapped_key) = 48),
  wrap_nonce   longblob NOT NULL CHECK (length(wrap_nonce) = 12),
  digest       longblob NOT NULL CHECK (length(digest) = 32)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS key_event (
  event_id   varchar(64) PRIMARY KEY,
  volume_id  varchar(64) NOT NULL,
  created_at bigint NOT NULL,
  op         varchar(16) NOT NULL
                    CHECK (op IN ('create', 'change_pin', 'adopt', 'restore')),
  actor      varchar(1020),
  digest     longblob NOT NULL
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_nopad_bin;

-- ----------------------------------------------------------------------------
-- Indexes. MariaDB has no partial index: the reference's "WHERE archived = 0"
-- indexes cover every edge here. InnoDB indexes a foreign key's referencing
-- side by itself, so the extra ones schema.postgres.sql adds are not needed.
-- ----------------------------------------------------------------------------

CREATE INDEX IF NOT EXISTS edge_from_active ON edge (from_id);
CREATE INDEX IF NOT EXISTS edge_from_name   ON edge (from_id, name, to_id);
CREATE INDEX IF NOT EXISTS edge_to_active   ON edge (to_id);
CREATE INDEX IF NOT EXISTS edge_to_any      ON edge (to_id);
CREATE INDEX IF NOT EXISTS edge_volume      ON edge (volume_id);
CREATE INDEX IF NOT EXISTS key_event_volume ON key_event (volume_id, created_at);
CREATE INDEX IF NOT EXISTS lock_mount       ON `lock` (mount_id);

-- ----------------------------------------------------------------------------
-- Guard triggers: refuse-only. Each raises the message schema.sql raises, as
-- an integrity constraint violation (SQLSTATE 23000), which is what SQLite's
-- RAISE(ABORT, ...) is to a driver.
--
-- A trigger here has no WHEN and no "UPDATE OF column", so the conditions
-- live in the bodies, and "the statement named the column" becomes "the
-- value changed".
-- ----------------------------------------------------------------------------

DELIMITER //

CREATE OR REPLACE TRIGGER node_guard_type
BEFORE INSERT ON node FOR EACH ROW
BEGIN
  IF NEW.type NOT IN ('container', 'entry', 'symlink', 'fifo', 'socket') THEN
    SIGNAL SQLSTATE '23000' SET MESSAGE_TEXT = 'NODE-2: unknown node type';
  END IF;
END
//

-- A trigger may not write the table it fires on, so the reference's
-- node_touch_name and node_touch_owner (AFTER triggers that update the node)
-- are done here, on the row before it is written. The effect is the same:
-- the trigger's clock wins over a value the statement gave.
CREATE OR REPLACE TRIGGER node_guard_type_upd
BEFORE UPDATE ON node FOR EACH ROW
BEGIN
  IF NEW.type NOT IN ('container', 'entry', 'symlink', 'fifo', 'socket') THEN
    SIGNAL SQLSTATE '23000' SET MESSAGE_TEXT = 'NODE-2: unknown node type';
  END IF;
  IF NEW.name <> OLD.name THEN
    SET NEW.modified_at = CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED);
    SET NEW.ctime = NEW.modified_at;
  END IF;
  IF NOT (NEW.uid <=> OLD.uid AND NEW.gid <=> OLD.gid AND NEW.mode <=> OLD.mode) THEN
    SET NEW.ctime = CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED);
  END IF;
END
//

-- edge_guard_from_type, edge_guard_name, edge_guard_single_parent and
-- edge_guard_volume of schema.sql, in that order.
--
-- An empty name means "the node's own name". In schema.sql the statement
-- that places a node reads that name itself (mutation.create_edge). Here a
-- statement may not read a table one of its triggers writes, and
-- edge_touch_ctime writes the node; so create_edge sends '' and the name is
-- read here. No placement is named '' otherwise. NULL is refused as before.
CREATE OR REPLACE TRIGGER edge_guard_insert
BEFORE INSERT ON edge FOR EACH ROW
BEGIN
  DECLARE from_type   varchar(16);
  DECLARE from_volume varchar(64);
  DECLARE to_type     varchar(16);
  DECLARE to_volume   varchar(64);
  SELECT type, volume_id INTO from_type, from_volume FROM node WHERE node_id = NEW.from_id;
  SELECT type, volume_id INTO to_type,   to_volume   FROM node WHERE node_id = NEW.to_id;
  IF from_type <> 'container' THEN
    SIGNAL SQLSTATE '23000' SET MESSAGE_TEXT = 'EDGE-4: edge.from_id must reference a container';
  END IF;
  IF NEW.name = '' THEN
    SET NEW.name = (SELECT name FROM node WHERE node_id = NEW.to_id);
  END IF;
  IF NEW.name IS NULL THEN
    SIGNAL SQLSTATE '23000'
      SET MESSAGE_TEXT = 'D-5: edge.name must be set (era 3: no null placement names)';
  END IF;
  IF NEW.archived = 0 AND to_type = 'container'
     AND EXISTS (SELECT 1 FROM edge WHERE to_id = NEW.to_id AND archived = 0) THEN
    SIGNAL SQLSTATE '23000' SET MESSAGE_TEXT = 'PI-1: container already has an active placement';
  END IF;
  IF (from_volume IS NOT NULL AND from_volume <> NEW.volume_id)
     OR (to_volume IS NOT NULL AND to_volume <> NEW.volume_id) THEN
    SIGNAL SQLSTATE '23000'
      SET MESSAGE_TEXT = 'PI-6: edge.volume_id must match its endpoints'' volume';
  END IF;
END
//

CREATE OR REPLACE TRIGGER edge_guard_single_parent_upd
BEFORE UPDATE ON edge FOR EACH ROW
BEGIN
  IF NEW.archived = 0 AND OLD.archived = 1
     AND (SELECT type FROM node WHERE node_id = NEW.to_id) = 'container'
     AND EXISTS (SELECT 1 FROM edge
                 WHERE to_id = NEW.to_id AND archived = 0
                   AND edge_id <> NEW.edge_id) THEN
    SIGNAL SQLSTATE '23000' SET MESSAGE_TEXT = 'PI-1: container already has an active placement';
  END IF;
END
//

CREATE OR REPLACE TRIGGER mount_guard_access
BEFORE INSERT ON mount FOR EACH ROW
BEGIN
  IF NEW.access NOT IN ('ro', 'rw') THEN
    SIGNAL SQLSTATE '23000' SET MESSAGE_TEXT = 'ACC: unknown mount access mode';
  END IF;
END
//

CREATE OR REPLACE TRIGGER mount_guard_access_upd
BEFORE UPDATE ON mount FOR EACH ROW
BEGIN
  IF NEW.access NOT IN ('ro', 'rw') THEN
    SIGNAL SQLSTATE '23000' SET MESSAGE_TEXT = 'ACC: unknown mount access mode';
  END IF;
END
//

-- volume_guard_id and volume_guard_key of schema.sql, in one trigger. It
-- fires on every update of a volume row, the watermark's included, and
-- compares five short values then.
CREATE OR REPLACE TRIGGER volume_guard_key
BEFORE UPDATE ON volume FOR EACH ROW
BEGIN
  IF NOT (NEW.volume_id <=> OLD.volume_id) THEN
    SIGNAL SQLSTATE '23000' SET MESSAGE_TEXT = 'key record: a volume_id never changes';
  END IF;
  IF (NOT (NEW.enc_mode <=> OLD.enc_mode
           AND NEW.wrapped_key <=> OLD.wrapped_key
           AND NEW.wrap_nonce <=> OLD.wrap_nonce)
      OR (OLD.root_node_id IS NOT NULL AND NEW.root_node_id IS NOT NULL
          AND NEW.root_node_id <> OLD.root_node_id))
     AND NOT EXISTS (SELECT 1 FROM volume_key k
                     WHERE k.volume_id = NEW.volume_id
                       AND k.root_node_id = NEW.root_node_id
                       AND k.enc_mode = NEW.enc_mode
                       AND k.wrapped_key = NEW.wrapped_key
                       AND k.wrap_nonce = NEW.wrap_nonce) THEN
    SIGNAL SQLSTATE '23000' SET MESSAGE_TEXT = 'key record: the volume row must match its volume_key copy';
  END IF;
END
//

-- ----------------------------------------------------------------------------
-- Touch triggers and the commit record: these do work, the same work as in
-- schema.sql. An entry outside any volume has no chunk size: `chunks` is then
-- NULL and its NOT NULL refuses the commit, as in schema.sql.
-- ----------------------------------------------------------------------------

CREATE OR REPLACE TRIGGER content_commit_insert
AFTER INSERT ON content FOR EACH ROW
BEGIN
  IF NEW.version > 0 THEN
    INSERT INTO content_commit (content_id, version, size, chunks)
    VALUES (NEW.node_id, NEW.version, NEW.size, (
      SELECT (NEW.size + v.chunk_size - 1) DIV v.chunk_size
      FROM node n JOIN volume v ON v.volume_id = n.volume_id
      WHERE n.node_id = NEW.node_id))
    ON DUPLICATE KEY UPDATE size = VALUES(size), chunks = VALUES(chunks);
  END IF;
END
//

-- node_touch_content and content_commit_update of schema.sql.
CREATE OR REPLACE TRIGGER content_commit_update
AFTER UPDATE ON content FOR EACH ROW
BEGIN
  DECLARE now_ns bigint DEFAULT CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED);
  IF NOT (NEW.version <=> OLD.version AND NEW.content_hash <=> OLD.content_hash) THEN
    UPDATE node SET modified_at = now_ns, ctime = now_ns WHERE node_id = NEW.node_id;
  END IF;
  IF NEW.version > 0 THEN
    INSERT INTO content_commit (content_id, version, size, chunks)
    VALUES (NEW.node_id, NEW.version, NEW.size, (
      SELECT (NEW.size + v.chunk_size - 1) DIV v.chunk_size
      FROM node n JOIN volume v ON v.volume_id = n.volume_id
      WHERE n.node_id = NEW.node_id))
    ON DUPLICATE KEY UPDATE size = VALUES(size), chunks = VALUES(chunks);
  END IF;
END
//

CREATE OR REPLACE TRIGGER edge_touch_ctime
AFTER INSERT ON edge FOR EACH ROW
BEGIN
  IF NEW.archived = 0 THEN
    UPDATE node SET ctime = CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED)
    WHERE node_id = NEW.to_id;
  END IF;
END
//

CREATE OR REPLACE TRIGGER edge_touch_ctime_arch
AFTER UPDATE ON edge FOR EACH ROW
BEGIN
  IF NEW.archived <> OLD.archived THEN
    UPDATE node SET ctime = CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED)
    WHERE node_id = NEW.to_id;
  END IF;
END
//

DELIMITER ;

-- ----------------------------------------------------------------------------
-- Views, in dependency order: a view must exist before another names it.
-- ----------------------------------------------------------------------------

CREATE OR REPLACE VIEW active_edge AS
  SELECT * FROM edge WHERE archived = 0;

CREATE OR REPLACE VIEW node_parent AS
  SELECT to_id AS node_id, from_id AS parent_id, volume_id, edge_id
  FROM active_edge;

CREATE OR REPLACE VIEW node_ancestor AS
  WITH RECURSIVE walk (node_id, ancestor_id, depth) AS (
    SELECT node_id, parent_id, 1 FROM node_parent
    UNION ALL
    SELECT w.node_id, np.parent_id, w.depth + 1
    FROM walk w JOIN node_parent np ON np.node_id = w.ancestor_id
    WHERE w.depth < 256
  )
  SELECT * FROM walk;

-- A recursive walk's columns take the seed's types: the NULLs are given the
-- width of an id, or every id below the root would be cut to nothing.
CREATE OR REPLACE VIEW subtree AS
  WITH RECURSIVE walk (root_id, node_id, parent_id, edge_id, depth) AS (
    SELECT n.node_id, n.node_id, CAST(NULL AS char(64)), CAST(NULL AS char(64)), 0
    FROM node n
    UNION ALL
    SELECT w.root_id, np.node_id, np.parent_id, np.edge_id, w.depth + 1
    FROM walk w JOIN node_parent np ON np.parent_id = w.node_id
    WHERE w.depth < 256
  )
  SELECT * FROM walk
  ORDER BY root_id, depth, edge_id, node_id;

CREATE OR REPLACE VIEW directory_listing AS
  SELECT
    container_id,
    node_id,
    name,
    type,
    edge_id,
    (node_id = win_max) AS visible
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

CREATE OR REPLACE VIEW volatile_node AS
  SELECT n.node_id
  FROM node n
  WHERE NOT EXISTS (SELECT 1 FROM edge   e WHERE e.to_id        = n.node_id)
    AND NOT EXISTS (SELECT 1 FROM volume v WHERE v.root_node_id = n.node_id);

CREATE OR REPLACE VIEW detached_node AS
  SELECT n.node_id
  FROM node n
  WHERE EXISTS     (SELECT 1 FROM edge e WHERE e.to_id = n.node_id AND e.archived = 1)
    AND NOT EXISTS (SELECT 1 FROM active_edge ae WHERE ae.to_id = n.node_id)
    AND NOT EXISTS (SELECT 1 FROM volume v WHERE v.root_node_id = n.node_id);

-- greatest() is NULL when the policy is NULL, as SQLite's two-argument max().
CREATE OR REPLACE VIEW effective_retention AS
  SELECT
    c.node_id,
    c.version AS committed,
    CASE
      WHEN EXISTS (SELECT 1 FROM active_edge ae WHERE ae.to_id = c.node_id)
        OR EXISTS (SELECT 1 FROM volume r WHERE r.root_node_id = c.node_id)
        THEN greatest(coalesce(c.retention_keep, v.retention_keep), 1)
      ELSE nullif(v.retention_on_delete, -1)
    END AS keep
  FROM content c
  JOIN node   n ON n.node_id   = c.node_id
  JOIN volume v ON v.volume_id = n.volume_id;

CREATE OR REPLACE VIEW retention_floor AS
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

CREATE OR REPLACE VIEW retained_version AS
  SELECT k.content_id, k.version
  FROM retention_floor f
  JOIN content_commit k
    ON k.content_id = f.content_id
   AND k.version >= f.floor AND k.version <= f.committed;

CREATE OR REPLACE VIEW valid_mount AS
  SELECT * FROM mount
  WHERE state <> 'unmounted'
    AND (expires_at IS NULL
         OR expires_at > CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED));

CREATE OR REPLACE VIEW valid_lock AS
  SELECT l.*
  FROM `lock` l JOIN valid_mount vm ON vm.mount_id = l.mount_id
  WHERE l.expires_at IS NULL
     OR l.expires_at > CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED);

CREATE OR REPLACE VIEW purgeable_node AS
  SELECT d.node_id
  FROM detached_node d
  JOIN node   n ON n.node_id   = d.node_id
  JOIN volume v ON v.volume_id = n.volume_id
  WHERE v.retention_on_delete = 0
    AND NOT EXISTS (SELECT 1 FROM active_edge ae WHERE ae.from_id = d.node_id)
    AND d.node_id NOT IN (SELECT node_id FROM valid_lock);

CREATE OR REPLACE VIEW prunable_lock AS
  SELECT l.* FROM `lock` l
  WHERE l.lock_id NOT IN (SELECT lock_id FROM valid_lock);

CREATE OR REPLACE VIEW mount_lock AS
  SELECT
    l.lock_id, l.mount_id, l.node_id,
    l.expires_at AS lock_expires,
    m.state      AS mount_state,
    m.expires_at AS mount_expires,
    (m.state <> 'unmounted'
     AND (m.expires_at IS NULL
          OR m.expires_at > CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED))
     AND (l.expires_at IS NULL
          OR l.expires_at > CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED))
    ) AS valid
  FROM `lock` l JOIN mount m ON m.mount_id = l.mount_id;

CREATE OR REPLACE VIEW health_anomaly AS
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
