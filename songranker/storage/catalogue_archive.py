"""Reversible catalogue removal. JSON records live in the same transaction and backups as play."""
import json
from collections import defaultdict

from songranker.storage.preference_state import rebuild_preference_ratings


SONG_TABLES = (
    "song_details", "song_artists", "song_genres", "song_sources",
    "song_vibe_positions", "song_vibe_progress", "trivia_adjustments",
    "trivia_rounds", "preference_rating_seeds", "preference_rating_overrides",
    "tournament_entries",
)
SLOTS = {
    "tournaments": ("champion_id", "runner_up_id", "third_place_id", "fourth_place_id"),
    "tournament_matches": ("song1_id", "song2_id", "winner_id", "loser_id"),
}
GENERATED = {
    "song_details": ("song_id",), "song_vibe_positions": ("song_id", "map_id"),
    "song_vibe_progress": ("song_id",),
}


def available(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalogue_archives'").fetchone()


def archive_list(conn):
    if not available(conn):
        return []
    return [dict(row) for row in conn.execute("""
        SELECT id,kind,original_id,title,created_at,json_array_length(payload,'$.songs') AS tracks
        FROM catalogue_archives ORDER BY id DESC
    """)]


def bracket_paused(conn, tournament_id):
    """An in-progress bracket waits for its original participants, including eliminated entries."""
    return bool(available(conn) and conn.execute("""
        SELECT 1 FROM catalogue_archives a, json_each(a.payload,'$.tournament_entries') e
        WHERE json_extract(e.value,'$.tournament_id')=? LIMIT 1
    """, (tournament_id,)).fetchone())


def archive(conn, kind, record_id):
    """Move catalogue rows and history out of play under the caller's immediate write lock."""
    if kind not in ("songs", "albums"):
        raise ValueError("Select a song or album.")
    row = conn.execute(f"SELECT * FROM {kind} WHERE id=?", (record_id,)).fetchone()
    if not row:
        raise ValueError("This item is no longer in the active catalogue.")
    conn.execute("""CREATE TABLE IF NOT EXISTS catalogue_archives(
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, original_id INTEGER NOT NULL,
        title TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        payload TEXT NOT NULL, UNIQUE(kind,original_id))""")
    songs = [dict(row)] if kind == "songs" else [
        dict(s) for s in conn.execute("SELECT * FROM songs WHERE album_id=?", (record_id,))]
    data = {"songs": songs, "albums": [dict(row)] if kind == "albums" else []}
    ids = json.dumps([s["id"] for s in songs])
    selected = "IN (SELECT value FROM json_each(:ids))"

    def read(table, condition):
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table} WHERE {condition}", {"ids": ids})]

    for table in SONG_TABLES:
        data[table] = read(table, f"song_id {selected}")
    # Save lookup data as well. Empty-release cleanup can run while a song is away.
    data["parents"] = read("albums", f"id IN (SELECT album_id FROM songs WHERE id {selected})")
    data["artists"] = read("artists", f"id IN (SELECT artist_id FROM song_artists WHERE song_id {selected})")
    data["genres"] = read("genres", f"id IN (SELECT genre_id FROM song_genres WHERE song_id {selected})")
    data["vibe_rounds"] = read("vibe_rounds", f"song_id {selected}")
    votes = f"winner_id {selected} OR loser_id {selected}"
    events = f"SELECT id FROM preference_events WHERE {votes} UNION SELECT event_id FROM preference_corrections WHERE {votes}"
    data["runs"] = read("challenge_runs", f"id IN (SELECT run_id FROM trivia_rounds WHERE song_id {selected})")
    data["events"] = read("preference_events", f"id IN ({events})")
    if conn.execute(f"""SELECT 1 FROM preference_effective WHERE active=1 AND id IN ({events})
            AND id <= (SELECT cutoff_event_id FROM preference_replay_state)""", {"ids": ids}).fetchone():
        raise ValueError("This selection includes protected legacy votes with no replayable baseline.")
    data["corrections"] = read("preference_corrections", f"event_id IN ({events})")
    conn.execute(f"DELETE FROM preference_events WHERE id IN ({events})", {"ids": ids})
    conn.execute(f"""UPDATE preference_offers SET status='cancelled',closed_at=CURRENT_TIMESTAMP
        WHERE status='open' AND (song1_id {selected} OR song2_id {selected})""", {"ids": ids})
    # Shelves are graded as a complete set. Hold the entire round until all tracks return.
    shelves = f"SELECT round_id FROM album_shelf_items WHERE song_id {selected}"
    data["shelves"] = read("album_shelf_rounds", f"id IN ({shelves})")
    data["items"] = read("album_shelf_items", f"round_id IN ({shelves})")
    conn.execute(f"DELETE FROM album_shelf_rounds WHERE id IN ({shelves})", {"ids": ids})
    data["slots"] = []
    for table, columns in SLOTS.items():
        for column in columns:
            for slot in conn.execute(f"SELECT id,{column} FROM {table} WHERE {column} {selected}", {"ids": ids}):
                data["slots"].append([table, column, *slot])
            conn.execute(f"UPDATE {table} SET {column}=NULL WHERE {column} {selected}", {"ids": ids})
    for table in ("song_artists", "song_genres", "tournament_entries", "trivia_rounds", "preference_rating_overrides"):
        conn.execute(f"DELETE FROM {table} WHERE song_id {selected}", {"ids": ids})
    conn.execute(f"DELETE FROM songs WHERE id {selected}", {"ids": ids})
    if kind == "albums":
        conn.execute("DELETE FROM albums WHERE id=?", (record_id,))
    cursor = conn.execute("INSERT INTO catalogue_archives(kind,original_id,title,payload) VALUES(?,?,?,?)",
                          (kind, record_id, row["title"], json.dumps(data, ensure_ascii=False)))
    rebuild_preference_ratings(conn)
    return cursor.lastrowid


def insert_rows(conn, table, rows):
    """Restore original keys and update only defaults created by song insert triggers."""
    columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    if not rows:
        return
    names = ",".join('"' + name.replace('"', '""') + '"' for name in columns)
    sql = f"INSERT INTO {table} ({names}) VALUES ({','.join('?' for _ in columns)})"
    if table in GENERATED:
        keys = GENERATED[table]
        changes = ",".join(f"{key}=excluded.{key}" for key in columns if key not in keys)
        sql += f" ON CONFLICT({','.join(keys)}) DO UPDATE SET {changes}"
    conn.executemany(sql, ([row[key] for key in columns] for row in rows))


def restore(conn, archive_id):
    """Restore shared results once, regardless of which participant is restored first."""
    if not available(conn):
        raise ValueError("Archive unavailable.")
    archives = {r["id"]: json.loads(r["payload"]) for r in conn.execute("SELECT id,payload FROM catalogue_archives")}
    data = archives.pop(archive_id, None)
    if data is None:
        raise ValueError("This archive has already been restored or removed.")
    owners = {song["id"]: key for key, item in archives.items() for song in item["songs"]}
    archived_albums = {album["id"] for item in archives.values() for album in item["albums"]}
    if any(song["album_id"] in archived_albums for song in data["songs"]):
        raise ValueError("Restore the archived parent album first.")
    for table, rows in (("albums", data["albums"] or data["parents"]),
                        ("artists", data["artists"]), ("genres", data["genres"])):
        present = {r[0] for r in conn.execute(f"SELECT id FROM {table}")}
        insert_rows(conn, table, [r for r in rows if r["id"] not in present])
    runs = {r[0] for r in conn.execute("SELECT id FROM challenge_runs")}
    insert_rows(conn, "challenge_runs", [dict(r, ended_at=r["ended_at"] or r["created_at"])
                                        for r in data["runs"] if r["id"] not in runs])
    for source in data["song_sources"]:
        if conn.execute("SELECT 1 FROM song_sources WHERE provider=? AND external_id=?",
                        (source["provider"], source["external_id"])).fetchone():
            raise ValueError("This Apple track has been linked to another song. Resolve the duplicate before restoring.")

    insert_rows(conn, "songs", data["songs"])
    for table in SONG_TABLES:
        rows = data[table]
        if table == "trivia_rounds":
            rows = [r for r in rows if r["completed_at"] is not None]
        if table == "tournament_entries":
            existing = {r[0] for r in conn.execute("SELECT id FROM tournaments")}
            rows = [r for r in rows if r["tournament_id"] in existing]
        insert_rows(conn, table, rows)
    for table, column, key, sid in data["slots"]:
        if column not in SLOTS.get(table, ()):
            raise ValueError("Unknown tournament slot.")
        conn.execute(f"UPDATE {table} SET {column}=? WHERE id=? AND {column} IS NULL", (sid, key))
    active = {r[0] for r in conn.execute("SELECT id FROM songs")}
    offers = {r[0] for r in conn.execute("SELECT token FROM preference_offers")}
    active_albums = {r[0] for r in conn.execute("SELECT id FROM albums")}
    changed = set()
    for parent, children, child_key, table, child_table in (
        ("events", "corrections", "event_id", "preference_events", "preference_corrections"),
        ("shelves", "items", "round_id", "album_shelf_rounds", "album_shelf_items"),
    ):
        grouped = defaultdict(list)
        for child in data[children]:
            grouped[child[child_key]].append(child)
        ready, linked = [], []
        for row in data[parent]:
            related = grouped[row["id"]]
            if parent == "events":
                if row["offer_token"] not in offers:
                    row["offer_token"] = None
                participants = [r[key] for r in [row, *related] for key in ("winner_id", "loser_id")]
            else:
                if row["completed_at"] is None:
                    continue
                participants = [r["song_id"] for r in related]
            waiting = next((owners[sid] for sid in participants if sid in owners), None)
            if waiting is not None:
                archives[waiting][parent].append(row)
                archives[waiting][children].extend(related)
                changed.add(waiting)
            else:
                # A permanent deletion during the archive must never resurrect a ghost result.
                if parent == "events" and any(sid is not None and sid not in active for sid in participants):
                    continue
                if parent == "shelves":
                    for item in related:
                        if item["song_id"] not in active:
                            item["song_id"] = None
                        if item["album_id"] not in active_albums:
                            item["album_id"] = None
                ready.append(row)
                linked.extend(related)
        insert_rows(conn, table, ready)
        insert_rows(conn, child_table, linked)
    for key in changed:
        conn.execute("UPDATE catalogue_archives SET payload=? WHERE id=?", (json.dumps(archives[key]), key))
    rebuild_preference_ratings(conn)
    conn.execute("DELETE FROM catalogue_archives WHERE id=?", (archive_id,))
