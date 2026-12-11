-- Relational model for the issue snapshot. Idempotent: safe to run on every start.
-- Constraints mirror the Pydantic limits in domain.py (the app validates first; the
-- database is the second line of defense).

CREATE TABLE IF NOT EXISTS issues (
    id    BIGINT PRIMARY KEY CHECK (id > 0),
    title TEXT   NOT NULL CHECK (char_length(title) BETWEEN 1 AND 160),
    body  TEXT   NOT NULL CHECK (char_length(body) BETWEEN 1 AND 4000),
    state TEXT   NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed'))
);

CREATE TABLE IF NOT EXISTS labels (
    id   INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name TEXT NOT NULL UNIQUE CHECK (char_length(name) BETWEEN 1 AND 40)
);

-- Many-to-many; `position` preserves the label order of the original issue.
CREATE TABLE IF NOT EXISTS issue_labels (
    issue_id BIGINT   NOT NULL REFERENCES issues (id) ON DELETE CASCADE,
    label_id INTEGER  NOT NULL REFERENCES labels (id) ON DELETE RESTRICT,
    position SMALLINT NOT NULL CHECK (position BETWEEN 0 AND 9),
    PRIMARY KEY (issue_id, label_id),
    UNIQUE (issue_id, position)
);

CREATE INDEX IF NOT EXISTS issues_state_idx ON issues (state, id);
CREATE INDEX IF NOT EXISTS issue_labels_label_idx ON issue_labels (label_id);
