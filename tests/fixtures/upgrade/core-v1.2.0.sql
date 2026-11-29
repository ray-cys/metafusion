CREATE TABLE media_state (
            cache_key TEXT PRIMARY KEY,
            server_id TEXT,
            library_uuid TEXT,
            library_name TEXT,
            rating_key TEXT,
            media_type TEXT,
            tmdb_id TEXT,
            title TEXT,
            year INTEGER,
            plex_updated_at TEXT,
            config_fingerprint TEXT,
            payload TEXT NOT NULL
        ) WITHOUT ROWID;
CREATE TABLE identity_bindings (
            server_id TEXT NOT NULL,
            library_uuid TEXT NOT NULL,
            rating_key TEXT NOT NULL,
            media_type TEXT NOT NULL,
            tmdb_id TEXT NOT NULL,
            plex_fingerprint TEXT NOT NULL,
            confidence TEXT NOT NULL,
            source TEXT,
            match_reason TEXT,
            title TEXT,
            year INTEGER,
            validated_at TEXT NOT NULL,
            last_used_at TEXT NOT NULL,
            PRIMARY KEY (server_id, library_uuid, rating_key)
        ) WITHOUT ROWID;
CREATE TABLE asset_ownership (
            cache_key TEXT NOT NULL,
            media_type TEXT NOT NULL,
            tmdb_id TEXT,
            asset_type TEXT NOT NULL,
            season_number TEXT NOT NULL DEFAULT '',
            source_path TEXT,
            destination TEXT NOT NULL,
            checksum TEXT,
            PRIMARY KEY (cache_key, asset_type, season_number),
            FOREIGN KEY (cache_key) REFERENCES media_state(cache_key)
                ON DELETE CASCADE
        ) WITHOUT ROWID;
CREATE TABLE cleanup_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at TEXT NOT NULL,
            source TEXT NOT NULL,
            action TEXT NOT NULL,
            status TEXT NOT NULL,
            server_id TEXT,
            library_uuid TEXT,
            library_name TEXT,
            rating_key TEXT,
            cache_key TEXT,
            media_type TEXT,
            title TEXT,
            year INTEGER,
            tmdb_id TEXT,
            imdb_id TEXT,
            tvdb_id TEXT,
            edition TEXT,
            output_type TEXT,
            season_number INTEGER,
            episode_number INTEGER,
            destination TEXT,
            checksum TEXT,
            reason TEXT,
            details TEXT
        );
PRAGMA user_version=7;
INSERT INTO media_state(cache_key,title,rating_key,payload) VALUES('movie:1','Fixture','1','{}');
INSERT INTO asset_ownership(cache_key,media_type,asset_type,destination,checksum) VALUES('movie:1','movie','poster','manual.jpg','previous');
INSERT INTO identity_bindings(server_id,library_uuid,rating_key,media_type,tmdb_id,plex_fingerprint,confidence,validated_at,last_used_at) VALUES('fixture','movies','1','movie','10','old','trusted','2020','2020');
INSERT INTO cleanup_history(occurred_at,source,action,status,rating_key) VALUES('2020','manual','remove','done','2');
