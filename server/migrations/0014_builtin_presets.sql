-- Admin edits to built-in narration pipelines, keyed by the built-in id ("whisper", "ocr", ...).
CREATE TABLE narration_builtin_presets (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    graph TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
