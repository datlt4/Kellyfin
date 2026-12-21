-- A library's narration pipeline: every video a scan finds new in it is queued with that preset, for that admin.
ALTER TABLE libraries ADD COLUMN narration_preset TEXT;
ALTER TABLE libraries ADD COLUMN narration_user INTEGER;
ALTER TABLE libraries ADD COLUMN narration_top INTEGER NOT NULL DEFAULT 0;  -- 1: those jobs go to the head of the queue
-- MeTube downloads started from Kellyfin. MeTube holds one entry per link at a time, so the requests (each subtitle
-- language, then the video) go one after another, each once MeTube has nothing left for the folder; after the last
-- one the library is scanned.
CREATE TABLE metube_downloads (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    folder TEXT NOT NULL,                -- relative to MeTube's download folder ('' = the folder itself)
    library_id INTEGER NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
    pending TEXT NOT NULL DEFAULT '[]',  -- JSON array of /add bodies not sent yet
    sent_at INTEGER NOT NULL,            -- when the last request went to MeTube
    created_at INTEGER NOT NULL,
    done_at INTEGER
);
