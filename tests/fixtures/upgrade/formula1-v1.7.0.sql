CREATE TABLE schema_info (
                    version INTEGER NOT NULL
                );
CREATE TABLE show_bindings (
                    season_year INTEGER PRIMARY KEY,
                    plex_rating_key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
INSERT INTO schema_info VALUES(1);
INSERT INTO show_bindings VALUES(2025,'3','Formula 1 (2025)','2025');
