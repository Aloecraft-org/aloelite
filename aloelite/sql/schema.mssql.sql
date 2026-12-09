-- ============================================================================
-- Aloelite schema, SQL Server dialect (SQL Server 2025 or Azure SQL Database)
--
-- The same tables, guards, touch triggers and views as schema.sql, which is
-- the reference and carries the reasoning behind each object and the
-- requirement ids. This file only says what SQL Server needs said
-- differently. A change to one schema file is a change to every one
-- (tests/test_schema_parity.py compares their tables, columns and views).
--
-- Mapping, decided once:
--   TEXT    -> varchar(n) Latin1_General_100_BIN2_UTF8   UTF-8, compared and
--                                 sorted by code point, as SQLite's BINARY.
--                                 An id is at most 64 bytes (a uuid7 is 36, a
--                                 chunk hash 64) and a name at most 1020 (255
--                                 characters of four bytes): a key column
--                                 needs a length here.
--   INTEGER -> bigint
--   BLOB    -> varbinary(max)
--   node.metadata (JSONB blob) -> varchar(max), the document as text
--
-- A comparison here pads the shorter string with spaces, under every
-- collation: 'a' = 'a ' is true. Two names that differ only in trailing
-- spaces are two names, so wherever a name is compared its length in bytes
-- is compared with it (DATALENGTH), here and in the statements.
--
-- How it is installed (aloelite/backends/mssql.py): batch by batch (a line
-- that says GO ends a batch, as in sqlcmd), in one transaction, under the
-- store's write lock, when the store is new or this file has changed since
-- the store last ran it. So every batch here must be safe to run again over
-- an existing store: a table or an index is made only if it is missing, and
-- triggers and views are CREATE OR ALTER. The schema era and this file's
-- hash live in aloelite_meta, which the backend owns.
--
-- The store is the connection's database and its user's default schema: one
-- store per database.
--
-- Session settings the script and every statement rely on, set by the
-- backend: ANSI_NULLS, QUOTED_IDENTIFIER, ANSI_PADDING, ANSI_WARNINGS,
-- CONCAT_NULL_YIELDS_NULL and ARITHABORT ON (an index with a WHERE needs
-- them).
--
-- The clock is written out where it is read, as
--   DATEDIFF_BIG(nanosecond, '1970-01-01', SYSUTCDATETIME())
-- nanoseconds since the unix epoch at 100 ns resolution.
--
-- A trigger here fires once for a statement, not once for a row: `inserted`
-- and `deleted` hold every row the statement wrote. A guard is an AFTER
-- trigger that looks at them and refuses with THROW, which undoes the
-- transaction; error 51000 is this schema's, and the backend reports it as
-- an integrity violation, which is what SQLite's RAISE(ABORT, ...) is to a
-- driver.
-- ============================================================================

-- ----------------------------------------------------------------------------
-- Base tables
-- ----------------------------------------------------------------------------

-- node.volume_id's foreign key is added after volume exists (below): the two
-- tables reference each other.
IF OBJECT_ID('node', 'U') IS NULL CREATE TABLE node (
  node_id     varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY,
  type        varchar(16)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL,     -- NODE-2, by node_guard_type
  name        varchar(1020) COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL,
  created_at  bigint NOT NULL,
  modified_at bigint,
  volume_id   varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8,
  metadata    varchar(max)  COLLATE Latin1_General_100_BIN2_UTF8,
  uid         bigint,
  gid         bigint,
  mode        bigint,
  atime       bigint,
  ctime       bigint
);
GO

IF OBJECT_ID('content', 'U') IS NULL CREATE TABLE content (
  node_id        varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY REFERENCES node (node_id) ON DELETE CASCADE,
  version        bigint NOT NULL DEFAULT 0,
  size           bigint NOT NULL DEFAULT 0,
  content_hash   varbinary(max),
  retention_keep bigint
);
GO

IF OBJECT_ID('content_chunk', 'U') IS NULL CREATE TABLE content_chunk (
  chunk_hash varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY,
  data       varbinary(max) NOT NULL,
  length     bigint         NOT NULL,
  N_c        varbinary(max) NOT NULL,
  enc_tag    varbinary(max) NOT NULL
);
GO

IF OBJECT_ID('content_version', 'U') IS NULL CREATE TABLE content_version (
  content_id  varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES node (node_id) ON DELETE CASCADE,
  version     bigint NOT NULL,
  chunk_index bigint NOT NULL,
  chunk_hash  varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES content_chunk (chunk_hash),
  proof       varbinary(max),
  PRIMARY KEY (content_id, version, chunk_index)
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'content_version_chunk')
CREATE INDEX content_version_chunk ON content_version (chunk_hash);

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'content_version_position')
CREATE INDEX content_version_position
  ON content_version (content_id, chunk_index, version);
GO

IF OBJECT_ID('content_commit', 'U') IS NULL CREATE TABLE content_commit (
  content_id varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES node (node_id) ON DELETE CASCADE,
  version    bigint NOT NULL,
  size       bigint NOT NULL,
  chunks     bigint NOT NULL,
  PRIMARY KEY (content_id, version)
);
GO

-- A UNIQUE constraint here lets only one row be NULL; a volume has no root
-- for a moment while it is made, so the uniqueness is an index over the
-- rows that have one (below).
IF OBJECT_ID('volume', 'U') IS NULL CREATE TABLE volume (
  volume_id    varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY,
  root_node_id varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 REFERENCES node (node_id),
  name         varchar(1020) COLLATE Latin1_General_100_BIN2_UTF8,
  created_at   bigint NOT NULL,
  api_version  bigint NOT NULL DEFAULT 1,
  chunk_size   bigint NOT NULL DEFAULT 1048576,
  wm_ts        bigint NOT NULL DEFAULT 0,
  wm_seq       bigint NOT NULL DEFAULT 0,
  enc_mode     varchar(16)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL DEFAULT 'none'
                      CHECK (enc_mode IN ('none', 'convergent', 'random')),
  wrapped_key  varbinary(max),
  wrap_nonce   varbinary(max),
  retention_keep      bigint CHECK (retention_keep IS NULL OR retention_keep >= 1),
  retention_on_delete bigint NOT NULL DEFAULT 1 CHECK (retention_on_delete >= -1)
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'volume_root_node')
CREATE UNIQUE INDEX volume_root_node ON volume (root_node_id) WHERE root_node_id IS NOT NULL;

IF OBJECT_ID('node_volume_id_fkey', 'F') IS NULL
ALTER TABLE node ADD CONSTRAINT node_volume_id_fkey
  FOREIGN KEY (volume_id) REFERENCES volume (volume_id);
GO

IF OBJECT_ID('edge', 'U') IS NULL CREATE TABLE edge (
  edge_id   varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY,
  from_id   varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES node (node_id),
  to_id     varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES node (node_id),
  volume_id varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES volume (volume_id),
  archived  bigint NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
  name      varchar(1020) COLLATE Latin1_General_100_BIN2_UTF8              -- never null, by edge_guard
);
GO

IF OBJECT_ID('mount', 'U') IS NULL CREATE TABLE mount (
  mount_id    varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY,
  volume_id   varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES volume (volume_id),
  mount_point varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES node (node_id),
  state       varchar(16)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL DEFAULT 'new'
                     CHECK (state IN ('new', 'active', 'unmounted')),
  expires_at  bigint,
  created_at  bigint NOT NULL,
  N_m         varbinary(max) NOT NULL,
  access      varchar(16)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL DEFAULT 'rw',   -- by mount_guard_access
  principal   varchar(1020) COLLATE Latin1_General_100_BIN2_UTF8,
  holder      varchar(1020) COLLATE Latin1_General_100_BIN2_UTF8
);
GO

IF OBJECT_ID('lock', 'U') IS NULL CREATE TABLE lock (
  lock_id     varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY,
  mount_id    varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES mount (mount_id) ON DELETE CASCADE,
  node_id     varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES node (node_id),
  read_count  bigint NOT NULL DEFAULT 0,
  write_count bigint NOT NULL DEFAULT 0,
  expires_at  bigint,
  created_at  bigint NOT NULL
);
GO

-- An xattr name is at most 255 bytes (XATTR_NAME_MAX), and the key of a
-- clustered index at most 900.
IF OBJECT_ID('xattr', 'U') IS NULL CREATE TABLE xattr (
  node_id varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL REFERENCES node (node_id) ON DELETE CASCADE,
  name    varchar(255)  COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL,
  value   varbinary(max) NOT NULL,
  PRIMARY KEY (node_id, name)
);
GO

-- era 6. The key record's second copy and its log (schema.sql says why
-- neither has a foreign key).
IF OBJECT_ID('volume_key', 'U') IS NULL CREATE TABLE volume_key (
  volume_id    varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY,
  root_node_id varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL,
  enc_mode     varchar(16)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL
                      CHECK (enc_mode IN ('convergent', 'random')),
  wrapped_key  varbinary(max) NOT NULL CHECK (DATALENGTH(wrapped_key) = 48),
  wrap_nonce   varbinary(max) NOT NULL CHECK (DATALENGTH(wrap_nonce) = 12),
  digest       varbinary(max) NOT NULL CHECK (DATALENGTH(digest) = 32)
);
GO

IF OBJECT_ID('key_event', 'U') IS NULL CREATE TABLE key_event (
  event_id   varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY,
  volume_id  varchar(64)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL,
  created_at bigint NOT NULL,
  op         varchar(16)   COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL
                    CHECK (op IN ('create', 'change_pin', 'adopt', 'restore')),
  actor      varchar(1020) COLLATE Latin1_General_100_BIN2_UTF8,
  digest     varbinary(max) NOT NULL
);
GO

-- ----------------------------------------------------------------------------
-- Indexes. SQL Server does not index a foreign key's referencing side by
-- itself, and deleting a node or a chunk then scans these tables: hence the
-- ones the reference does not have.
-- ----------------------------------------------------------------------------

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'edge_from_active')
CREATE INDEX edge_from_active ON edge (from_id) WHERE archived = 0;
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'edge_from_name')
CREATE INDEX edge_from_name   ON edge (from_id, name, to_id) WHERE archived = 0;
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'edge_to_active')
CREATE INDEX edge_to_active   ON edge (to_id)   WHERE archived = 0;
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'edge_to_any')
CREATE INDEX edge_to_any      ON edge (to_id);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'edge_volume')
CREATE INDEX edge_volume      ON edge (volume_id);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'key_event_volume')
CREATE INDEX key_event_volume ON key_event (volume_id, created_at);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'lock_mount')
CREATE INDEX lock_mount       ON lock (mount_id);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'node_volume')
CREATE INDEX node_volume      ON node (volume_id);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'edge_from_any')
CREATE INDEX edge_from_any    ON edge (from_id);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'lock_node')
CREATE INDEX lock_node        ON lock (node_id);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'mount_volume')
CREATE INDEX mount_volume     ON mount (volume_id);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'mount_point_node')
CREATE INDEX mount_point_node ON mount (mount_point);
GO

-- ----------------------------------------------------------------------------
-- Guard triggers: refuse-only. Each raises the message schema.sql raises.
-- ----------------------------------------------------------------------------

CREATE OR ALTER TRIGGER node_guard_type ON node AFTER INSERT, UPDATE AS
BEGIN
  SET NOCOUNT ON;
  IF EXISTS (SELECT 1 FROM inserted
             WHERE type NOT IN ('container', 'entry', 'symlink', 'fifo', 'socket'))
    THROW 51000, 'NODE-2: unknown node type', 1;
END
GO

-- edge_guard_from_type, edge_guard_name, edge_guard_single_parent and
-- edge_guard_volume of schema.sql, in that order. The rows are already in
-- the table when this runs, so "already has an active placement" is "has
-- more than one".
CREATE OR ALTER TRIGGER edge_guard_insert ON edge AFTER INSERT AS
BEGIN
  SET NOCOUNT ON;
  IF EXISTS (SELECT 1 FROM inserted i JOIN node f ON f.node_id = i.from_id
             WHERE f.type <> 'container')
    THROW 51000, 'EDGE-4: edge.from_id must reference a container', 1;
  IF EXISTS (SELECT 1 FROM inserted WHERE name IS NULL)
    THROW 51000, 'D-5: edge.name must be set (era 3: no null placement names)', 1;
  IF EXISTS (SELECT 1 FROM inserted i JOIN node t ON t.node_id = i.to_id
             WHERE i.archived = 0 AND t.type = 'container'
               AND (SELECT count(*) FROM edge e
                    WHERE e.to_id = i.to_id AND e.archived = 0) > 1)
    THROW 51000, 'PI-1: container already has an active placement', 1;
  IF EXISTS (SELECT 1 FROM inserted i
             JOIN node f ON f.node_id = i.from_id
             JOIN node t ON t.node_id = i.to_id
             WHERE (f.volume_id IS NOT NULL AND f.volume_id <> i.volume_id)
                OR (t.volume_id IS NOT NULL AND t.volume_id <> i.volume_id))
    THROW 51000, 'PI-6: edge.volume_id must match its endpoints'' volume', 1;
END
GO

CREATE OR ALTER TRIGGER edge_guard_single_parent_upd ON edge AFTER UPDATE AS
BEGIN
  SET NOCOUNT ON;
  IF NOT UPDATE(archived) RETURN;
  IF EXISTS (SELECT 1 FROM inserted i
             JOIN deleted d ON d.edge_id = i.edge_id
             JOIN node t ON t.node_id = i.to_id
             WHERE i.archived = 0 AND d.archived = 1 AND t.type = 'container'
               AND (SELECT count(*) FROM edge e
                    WHERE e.to_id = i.to_id AND e.archived = 0) > 1)
    THROW 51000, 'PI-1: container already has an active placement', 1;
END
GO

CREATE OR ALTER TRIGGER mount_guard_access ON mount AFTER INSERT, UPDATE AS
BEGIN
  SET NOCOUNT ON;
  IF EXISTS (SELECT 1 FROM inserted WHERE access NOT IN ('ro', 'rw'))
    THROW 51000, 'ACC: unknown mount access mode', 1;
END
GO

-- volume_guard_id and volume_guard_key of schema.sql, in one trigger. The
-- watermark update of every write transaction names none of the five
-- columns and returns at the first line.
CREATE OR ALTER TRIGGER volume_guard_key ON volume AFTER UPDATE AS
BEGIN
  SET NOCOUNT ON;
  IF NOT (UPDATE(volume_id) OR UPDATE(root_node_id) OR UPDATE(enc_mode)
          OR UPDATE(wrapped_key) OR UPDATE(wrap_nonce)) RETURN;
  IF EXISTS (SELECT 1 FROM inserted i
             WHERE NOT EXISTS (SELECT 1 FROM deleted d WHERE d.volume_id = i.volume_id))
    THROW 51000, 'key record: a volume_id never changes', 1;
  IF EXISTS (SELECT 1 FROM inserted i
             JOIN deleted d ON d.volume_id = i.volume_id
             WHERE (i.enc_mode <> d.enc_mode
                    OR (i.wrapped_key IS NULL AND d.wrapped_key IS NOT NULL)
                    OR (i.wrapped_key IS NOT NULL AND d.wrapped_key IS NULL)
                    OR i.wrapped_key <> d.wrapped_key
                    OR (i.wrap_nonce IS NULL AND d.wrap_nonce IS NOT NULL)
                    OR (i.wrap_nonce IS NOT NULL AND d.wrap_nonce IS NULL)
                    OR i.wrap_nonce <> d.wrap_nonce
                    OR (d.root_node_id IS NOT NULL AND i.root_node_id IS NOT NULL
                        AND i.root_node_id <> d.root_node_id))
               AND NOT EXISTS (SELECT 1 FROM volume_key k
                               WHERE k.volume_id = i.volume_id
                                 AND k.root_node_id = i.root_node_id
                                 AND k.enc_mode = i.enc_mode
                                 AND k.wrapped_key = i.wrapped_key
                                 AND k.wrap_nonce = i.wrap_nonce))
    THROW 51000, 'key record: the volume row must match its volume_key copy', 1;
END
GO

-- ----------------------------------------------------------------------------
-- Touch triggers and the commit record: these do work, the same work as in
-- schema.sql. UPDATE(column) is the reference's "UPDATE OF column": the
-- statement named it. A trigger does not fire itself here (the database's
-- RECURSIVE_TRIGGERS is off unless someone turned it on), so the two that
-- update the table they fire on run once.
-- ----------------------------------------------------------------------------

-- node_touch_content and content_commit_update of schema.sql, and
-- content_commit_insert. An entry outside any volume has no chunk size:
-- `chunks` is then NULL and its NOT NULL refuses the commit, as in
-- schema.sql.
CREATE OR ALTER TRIGGER content_commit_write ON content AFTER INSERT, UPDATE AS
BEGIN
  SET NOCOUNT ON;
  DECLARE @now bigint = DATEDIFF_BIG(nanosecond, '1970-01-01', SYSUTCDATETIME());
  IF EXISTS (SELECT 1 FROM deleted) AND (UPDATE(version) OR UPDATE(content_hash))
    UPDATE n SET modified_at = @now, ctime = @now
    FROM node n JOIN inserted i ON i.node_id = n.node_id;
  IF NOT EXISTS (SELECT 1 FROM deleted) OR UPDATE(version) OR UPDATE(size)
  BEGIN
    UPDATE k SET size = i.size, chunks = (i.size + v.chunk_size - 1) / v.chunk_size
    FROM content_commit k
    JOIN inserted i ON i.node_id = k.content_id AND i.version = k.version
    JOIN node n ON n.node_id = i.node_id
    LEFT JOIN volume v ON v.volume_id = n.volume_id
    WHERE i.version > 0;
    INSERT INTO content_commit (content_id, version, size, chunks)
    SELECT i.node_id, i.version, i.size, (i.size + v.chunk_size - 1) / v.chunk_size
    FROM inserted i
    JOIN node n ON n.node_id = i.node_id
    LEFT JOIN volume v ON v.volume_id = n.volume_id
    WHERE i.version > 0
      AND NOT EXISTS (SELECT 1 FROM content_commit k
                      WHERE k.content_id = i.node_id AND k.version = i.version);
  END
END
GO

-- node_touch_name and node_touch_owner of schema.sql.
CREATE OR ALTER TRIGGER node_touch ON node AFTER UPDATE AS
BEGIN
  SET NOCOUNT ON;
  DECLARE @now bigint = DATEDIFF_BIG(nanosecond, '1970-01-01', SYSUTCDATETIME());
  IF UPDATE(name)
    UPDATE n SET modified_at = @now, ctime = @now
    FROM node n
    JOIN inserted i ON i.node_id = n.node_id
    JOIN deleted  d ON d.node_id = i.node_id
    WHERE i.name <> d.name OR DATALENGTH(i.name) <> DATALENGTH(d.name);
  IF UPDATE(uid) OR UPDATE(gid) OR UPDATE(mode)
    UPDATE n SET ctime = @now
    FROM node n JOIN inserted i ON i.node_id = n.node_id;
END
GO

CREATE OR ALTER TRIGGER edge_touch_ctime ON edge AFTER INSERT AS
BEGIN
  SET NOCOUNT ON;
  UPDATE n SET ctime = DATEDIFF_BIG(nanosecond, '1970-01-01', SYSUTCDATETIME())
  FROM node n
  WHERE n.node_id IN (SELECT to_id FROM inserted WHERE archived = 0);
END
GO

CREATE OR ALTER TRIGGER edge_touch_ctime_arch ON edge AFTER UPDATE AS
BEGIN
  SET NOCOUNT ON;
  IF NOT UPDATE(archived) RETURN;
  UPDATE n SET ctime = DATEDIFF_BIG(nanosecond, '1970-01-01', SYSUTCDATETIME())
  FROM node n
  WHERE n.node_id IN (SELECT i.to_id FROM inserted i
                      JOIN deleted d ON d.edge_id = i.edge_id
                      WHERE i.archived <> d.archived);
END
GO

-- ----------------------------------------------------------------------------
-- Views, in dependency order: a view must exist before another names it. A
-- view here has no ORDER BY; a statement that wants an order asks for it.
--
-- A recursive walk stops with an error after 100 steps unless the statement
-- that runs it says OPTION (MAXRECURSION 0), which a view cannot say for
-- itself. The backend adds it to every statement.
-- ----------------------------------------------------------------------------

CREATE OR ALTER VIEW active_edge AS
  SELECT * FROM edge WHERE archived = 0;
GO

CREATE OR ALTER VIEW node_parent AS
  SELECT to_id AS node_id, from_id AS parent_id, volume_id, edge_id
  FROM active_edge;
GO

CREATE OR ALTER VIEW node_ancestor AS
  WITH walk (node_id, ancestor_id, depth) AS (
    SELECT node_id, parent_id, 1 FROM node_parent
    UNION ALL
    SELECT w.node_id, np.parent_id, w.depth + 1
    FROM walk w JOIN node_parent np ON np.node_id = w.ancestor_id
    WHERE w.depth < 256
  )
  SELECT * FROM walk;
GO

-- A recursive walk's columns take the seed's types, which must be the
-- types of the step's.
CREATE OR ALTER VIEW subtree AS
  WITH walk (root_id, node_id, parent_id, edge_id, depth) AS (
    SELECT n.node_id, n.node_id,
           CAST(NULL AS varchar(64)) COLLATE Latin1_General_100_BIN2_UTF8,
           CAST(NULL AS varchar(64)) COLLATE Latin1_General_100_BIN2_UTF8, 0
    FROM node n
    UNION ALL
    SELECT w.root_id, np.node_id, np.parent_id, np.edge_id, w.depth + 1
    FROM walk w JOIN node_parent np ON np.parent_id = w.node_id
    WHERE w.depth < 256
  )
  SELECT * FROM walk;
GO

CREATE OR ALTER VIEW directory_listing AS
  SELECT
    container_id,
    node_id,
    name,
    type,
    edge_id,
    CAST(CASE WHEN node_id = win_max THEN 1 ELSE 0 END AS bigint) AS visible
  FROM (
    SELECT
      ae.from_id AS container_id,
      n.node_id,
      ae.name AS name,
      n.type,
      ae.edge_id,
      max(n.node_id) OVER (
        PARTITION BY ae.from_id, ae.name, DATALENGTH(ae.name)
      ) AS win_max
    FROM active_edge ae JOIN node n ON n.node_id = ae.to_id
  ) placed;
GO

CREATE OR ALTER VIEW volatile_node AS
  SELECT n.node_id
  FROM node n
  WHERE NOT EXISTS (SELECT 1 FROM edge   e WHERE e.to_id        = n.node_id)
    AND NOT EXISTS (SELECT 1 FROM volume v WHERE v.root_node_id = n.node_id);
GO

CREATE OR ALTER VIEW detached_node AS
  SELECT n.node_id
  FROM node n
  WHERE EXISTS     (SELECT 1 FROM edge e WHERE e.to_id = n.node_id AND e.archived = 1)
    AND NOT EXISTS (SELECT 1 FROM active_edge ae WHERE ae.to_id = n.node_id)
    AND NOT EXISTS (SELECT 1 FROM volume v WHERE v.root_node_id = n.node_id);
GO

-- greatest() skips a NULL where SQLite's two-argument max() returns it, and
-- "no policy" must stay NULL: hence the inner CASE.
CREATE OR ALTER VIEW effective_retention AS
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
GO

CREATE OR ALTER VIEW retention_floor AS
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
GO

CREATE OR ALTER VIEW retained_version AS
  SELECT k.content_id, k.version
  FROM retention_floor f
  JOIN content_commit k
    ON k.content_id = f.content_id
   AND k.version >= f.floor AND k.version <= f.committed;
GO

CREATE OR ALTER VIEW valid_mount AS
  SELECT * FROM mount
  WHERE state <> 'unmounted'
    AND (expires_at IS NULL OR expires_at > DATEDIFF_BIG(nanosecond, '1970-01-01', SYSUTCDATETIME()));
GO

CREATE OR ALTER VIEW valid_lock AS
  SELECT l.*
  FROM lock l JOIN valid_mount vm ON vm.mount_id = l.mount_id
  WHERE l.expires_at IS NULL OR l.expires_at > DATEDIFF_BIG(nanosecond, '1970-01-01', SYSUTCDATETIME());
GO

CREATE OR ALTER VIEW purgeable_node AS
  SELECT d.node_id
  FROM detached_node d
  JOIN node   n ON n.node_id   = d.node_id
  JOIN volume v ON v.volume_id = n.volume_id
  WHERE v.retention_on_delete = 0
    AND NOT EXISTS (SELECT 1 FROM active_edge ae WHERE ae.from_id = d.node_id)
    AND d.node_id NOT IN (SELECT node_id FROM valid_lock);
GO

CREATE OR ALTER VIEW prunable_lock AS
  SELECT l.* FROM lock l
  WHERE l.lock_id NOT IN (SELECT lock_id FROM valid_lock);
GO

CREATE OR ALTER VIEW mount_lock AS
  SELECT
    l.lock_id, l.mount_id, l.node_id,
    l.expires_at AS lock_expires,
    m.state      AS mount_state,
    m.expires_at AS mount_expires,
    CAST(CASE WHEN m.state <> 'unmounted'
     AND (m.expires_at IS NULL OR m.expires_at > DATEDIFF_BIG(nanosecond, '1970-01-01', SYSUTCDATETIME()))
     AND (l.expires_at IS NULL OR l.expires_at > DATEDIFF_BIG(nanosecond, '1970-01-01', SYSUTCDATETIME()))
    THEN 1 ELSE 0 END AS bigint) AS valid
  FROM lock l JOIN mount m ON m.mount_id = l.mount_id;
GO

CREATE OR ALTER VIEW health_anomaly AS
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
              OR DATALENGTH(v.wrapped_key) <> 48 OR DATALENGTH(v.wrap_nonce) <> 12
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
GO
