from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any

from settings import get_settings

try:
    from services import rights
except ModuleNotFoundError:  # scripts that put backend/services itself on sys.path
    import rights  # type: ignore[no-redef]

FTS_UNSAFE = re.compile(r'["\'*:^(){}[\]~-]')


def fts_match(query: str, *, prefix: bool = True) -> str | None:
    cleaned = FTS_UNSAFE.sub(" ", query)
    # A token with no letter or digit (a dash, "&") tokenizes to nothing, and an empty phrase makes the whole AND
    # query match nothing, so it is left out.
    tokens = [token for token in cleaned.split() if any(char.isalnum() for char in token)]
    if not tokens:
        return None
    parts = [f'"{token}"' for token in tokens[:-1]]
    # The last word is matched as a prefix while someone is typing; an exact lookup wants the whole word.
    parts.append(f'"{tokens[-1]}"*' if prefix else f'"{tokens[-1]}"')
    return " AND ".join(parts)


# Translation directions are named by language code; Zomi is ctd (ISO 639-3, Tedim). Callers and links
# from before 2026-10-27, when Siamsil labelled Zomi zom, still send en-zom and zom-en.
DIRECTION_PATTERN = "^(en-ctd|ctd-en|en-zom|zom-en)$"
LEGACY_DIRECTIONS = {"en-zom": "en-ctd", "zom-en": "ctd-en"}


def canonical_direction(direction: str | None) -> str | None:
    return LEGACY_DIRECTIONS.get(direction, direction) if direction else direction


# Translation direction -> the corpus side that holds the text being translated.
# English is stored in normalized_source_text and Zomi in normalized_target_text.
PARALLEL_FTS_COLUMN = {"en-ctd": "normalized_source_text", "ctd-en": "normalized_target_text"}
PARALLEL_LENGTH_COLUMN = {None: "normalized_source_text", **PARALLEL_FTS_COLUMN}
# Pairs Zomi reviewers rejected (build_language_db.py --reviews) are never shown, even on an exact match.
_EXACT_ORDER = " AND quality_flags NOT LIKE '%reviewer_rejected%' ORDER BY quality_score DESC, id LIMIT ?"
# An exact match ignores case and closing punctuation: "Thank you" finds "Thank you." and "Thank you!".
EXACT_FORMS = 4
_EXACT_IN = "(" + ", ".join("?" * EXACT_FORMS) + ")"
# An exact match is looked up among the pairs that full-text search finds for the query's words, never by scanning
# the table: lower(column) cannot use an index, so the old query read all ~1.8 million pairs on every search
# (about 1 s warm, ~20 s on a cold start). A sentence equal to the query holds all its words, so it is always
# among those pairs, and the answer is the same. CROSS JOIN keeps the full-text table as the outer loop.
_EXACT_CONDITION = {
    None: f"(lower(p.normalized_source_text) IN {_EXACT_IN} OR lower(p.normalized_target_text) IN {_EXACT_IN})",
    "en-ctd": f"lower(p.normalized_source_text) IN {_EXACT_IN}",
    "ctd-en": f"lower(p.normalized_target_text) IN {_EXACT_IN}",
}
PARALLEL_EXACT_SQL = {
    direction: (
        "SELECT p.* FROM parallel_fts CROSS JOIN parallel_sentences p ON p.id = parallel_fts.rowid "
        f"WHERE parallel_fts MATCH ? AND {condition} AND p.quality_flags NOT LIKE '%reviewer_rejected%' "
        "ORDER BY p.quality_score DESC, p.id LIMIT ?"
    )
    for direction, condition in _EXACT_CONDITION.items()
}


def exact_forms(text: str) -> list[str]:
    """The query in lower case, bare and with each closing mark, for PARALLEL_EXACT_SQL."""
    bare = text.strip().lower().rstrip(".!?").rstrip()
    return [bare, f"{bare}.", f"{bare}!", f"{bare}?"]


def split_zomi_definition(text: str | None) -> tuple[str | None, str | None]:
    """Split 'gloss; longer Zomi definition' without inventing English text."""
    value = (text or "").strip()
    if not value:
        return None, None
    if ";" in value:
        gloss, rest = value.split(";", 1)
        gloss = gloss.strip().rstrip(".")
        rest = rest.strip()
        if gloss and rest:
            return gloss, rest
    return value, value


def entry_zomi(entry: dict[str, Any]) -> str | None:
    """The Zomi to show for a presented dictionary entry in Translate and Siamsil AI.

    50K Translation Master rows carry their Zomi in `zomi` (`definition` is English);
    Zomi Standard Dictionary rows keep their Zomi definition in `definition`, as before.
    """
    return entry["zomi"] if entry.get("definition_language") == "en" else entry["definition"]


def has_parallel_corpus(con: sqlite3.Connection) -> bool:
    """True only when the database holds the parallel corpus; a withheld bundle has neither table."""
    names = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return {"parallel_sentences", "parallel_fts"} <= names


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


class LanguageEngine:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    @property
    def available(self) -> bool:
        return self.db_path.exists()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if not self.available:
            raise FileNotFoundError(
                f"Language database missing at {self.db_path}. "
                "Run python3 ml_pipeline/scripts/build_language_db.py"
            )
        uri = self.db_path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only=ON")
            yield con

    def counts(self) -> dict[str, int]:
        if not self.available:
            return {"dictionary_entries": 0, "parallel_sentences": 0, "verified_dictionary": 0}
        with self.connect() as con:
            dictionary = con.execute("SELECT COUNT(*) FROM dictionary_entries").fetchone()[0]
            verified = con.execute(
                "SELECT COUNT(*) FROM dictionary_entries WHERE verification_status = 'verified'"
            ).fetchone()[0]
            parallel = (con.execute("SELECT COUNT(*) FROM parallel_sentences").fetchone()[0]
                        if has_parallel_corpus(con) else 0)
        return {
            "dictionary_entries": dictionary,
            "verified_dictionary": verified,
            "parallel_sentences": parallel,
        }

    def release(self) -> str | None:
        """Version of the loaded language release, e.g. "v2", from its dataset_versions table."""
        if not self.available:
            return None
        with self.connect() as con:
            row = con.execute("SELECT version FROM dataset_versions ORDER BY id DESC LIMIT 1").fetchone()
        return row[0] if row else None

    def letter_counts(self) -> list[dict[str, Any]]:
        with self.connect() as con:
            rows = con.execute(
                """
                SELECT letter, COUNT(*) AS count
                FROM dictionary_entries
                WHERE letter IS NOT NULL AND letter != ''
                GROUP BY letter
                ORDER BY letter
                """
            ).fetchall()
        return [{"letter": row["letter"], "count": row["count"]} for row in rows]

    def get_entry(self, entry_id: int, *, include_examples: bool = False) -> dict[str, Any] | None:
        with self.connect() as con:
            row = con.execute("SELECT * FROM dictionary_entries WHERE id = ?", (entry_id,)).fetchone()
        entry = self._present_entry(row)
        if entry and include_examples:
            entry["examples"] = self.search_parallel(entry["english"], limit=3)
        return entry

    def word_of_day(self, seed: int) -> dict[str, Any] | None:
        with self.connect() as con:
            total = con.execute(
                "SELECT COUNT(*) FROM dictionary_entries WHERE definition IS NOT NULL AND definition != ''"
            ).fetchone()[0]
            if not total:
                return None
            offset = seed % total
            row = con.execute(
                """
                SELECT * FROM dictionary_entries
                WHERE definition IS NOT NULL AND definition != ''
                ORDER BY id
                LIMIT 1 OFFSET ?
                """,
                (offset,),
            ).fetchone()
        return self._present_entry(row)

    def search_dictionary(
        self,
        query: str = "",
        *,
        letter: str | None = None,
        direction: str = "en-ctd",
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self.connect() as con:
            return self._search_dictionary_rows(con, query, letter, direction, limit, offset)

    def _search_dictionary_rows(
        self, con: sqlite3.Connection, query: str, letter: str | None, direction: str, limit: int, offset: int,
    ) -> list[dict[str, Any]]:
        limit = min(max(limit, 1), 100)
        offset = max(offset, 0)
        params: list[Any] = []
        where: list[str] = []

        if letter:
            where.append("letter = ?")
            params.append(letter.upper()[:1])

        if query.strip():
            needle = query.strip().lower()
            found: list[sqlite3.Row] = []
            seen: set[int] = set()

            def add_rows(rows: list[sqlite3.Row]) -> None:
                for row in rows:
                    if row["id"] in seen:
                        continue
                    seen.add(row["id"])
                    found.append(row)

            letter_sql = " AND letter = ?" if letter else ""
            letter_params: list[Any] = [letter.upper()[:1]] if letter else []

            if direction != "ctd-en":
                add_rows(
                    con.execute(
                        f"""
                        SELECT * FROM dictionary_entries
                        WHERE normalized_word = ?{letter_sql}
                        ORDER BY flagged ASC, id
                        LIMIT ?
                        """,
                        [needle, *letter_params, limit],
                    ).fetchall()
                )
                if len(found) < limit:
                    add_rows(
                        con.execute(
                            f"""
                            SELECT * FROM dictionary_entries
                            WHERE normalized_word LIKE ?{letter_sql}
                            ORDER BY length(source_word) ASC, flagged ASC, id
                            LIMIT ?
                            """,
                            [f"{needle}%", *letter_params, limit],
                        ).fetchall()
                    )

            if direction == "ctd-en" and len(found) < limit:
                # Entries whose Zomi is exactly the word searched, or one of its ' ; '-separated
                # alternatives (50K Translation Master), before looser full-text matches.
                has_tier = "usage_tier" in {row[1] for row in con.execute("PRAGMA table_info(dictionary_entries)")}
                tier = ("CASE usage_tier WHEN 'A1' THEN 1 WHEN 'A2' THEN 2 WHEN 'B1' THEN 3 WHEN 'B2' THEN 4 "
                        "WHEN 'C1' THEN 5 WHEN 'C2' THEN 6 ELSE 7 END, ") if has_tier else ""
                add_rows(
                    con.execute(
                        f"""
                        SELECT * FROM dictionary_entries
                        WHERE (lower(definition) = ? OR ' ; ' || lower(definition) || ' ; ' LIKE ?){letter_sql}
                        ORDER BY flagged ASC, lower(definition) = ? DESC, {tier}length(source_word), id
                        LIMIT ?
                        """,
                        [needle, f"% ; {needle} ; %", *letter_params, needle, limit],
                    ).fetchall()
                )

            remaining = limit - len(found)
            match = fts_match(query)
            if remaining > 0 and match:
                exclude = ""
                # Headwords are English, definitions Zomi: search only the side translated from.
                column = "definition" if direction == "ctd-en" else "source_word"
                fts_params: list[Any] = [f"{column} : ({match})"]
                if seen:
                    exclude = f" AND e.id NOT IN ({','.join('?' for _ in seen)})"
                    fts_params.extend(seen)
                if letter:
                    exclude += " AND e.letter = ?"
                    fts_params.append(letter.upper()[:1])
                if direction == "ctd-en":
                    exclude += " AND e.definition IS NOT NULL"
                fts_params.extend([remaining, offset if not found else 0])
                add_rows(
                    con.execute(
                        f"""
                        SELECT e.*
                        FROM dictionary_fts
                        JOIN dictionary_entries e ON e.id = dictionary_fts.rowid
                        WHERE dictionary_fts MATCH ?{exclude}
                        ORDER BY e.flagged ASC, e.confidence DESC, e.id
                        LIMIT ? OFFSET ?
                        """,
                        fts_params,
                    ).fetchall()
                )

            if found:
                return [self._present_entry(row) for row in found[:limit]]

            if direction == "ctd-en":
                where.append("lower(definition) LIKE ?")
                params.append(f"%{needle}%")
            else:
                where.append("(normalized_word LIKE ? OR lower(source_word) LIKE ?)")
                params.extend([f"{needle}%", f"{needle}%"])

        clause = f"WHERE {' AND '.join(where)}" if where else ""
        order = "ORDER BY flagged ASC, source_word COLLATE NOCASE, id"
        rows = con.execute(
            f"SELECT * FROM dictionary_entries {clause} {order} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return [self._present_entry(row) for row in rows if row]

    def suggest_dictionary(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        needle = query.strip().lower()
        if not needle:
            return []
        with self.connect() as con:
            rows = con.execute(
                """
                SELECT id, source_word, part_of_speech, definition, verification_status
                FROM dictionary_entries
                WHERE normalized_word LIKE ? OR lower(source_word) LIKE ?
                ORDER BY length(source_word) ASC, flagged ASC, id
                LIMIT ?
                """,
                (f"{needle}%", f"{needle}%", min(max(limit, 1), 20)),
            ).fetchall()
        return [dict(row) for row in rows]

    def search_parallel(self, query: str, limit: int = 20, direction: str | None = None,
                        uses: tuple[str, ...] = ("display",)) -> list[dict[str, Any]]:
        """Corpus pairs matching the query. With a direction, only the side being translated from is searched.

        Served only when the switch is on AND the rights register clears the corpus for every use in `uses`, as a
        whole or as verified subsets (then only their pairs). Siamsil AI also passes "retrieval"."""
        if not get_settings().serve_parallel_corpus:
            return []
        cleared_ids = rights.usable_ids("parallel_corpus", *uses)
        if cleared_ids is not None and not cleared_ids:
            return []
        match = fts_match(query)
        if not match:
            return []
        with self.connect() as con:
            if not has_parallel_corpus(con):  # a bundle packaged without the corpus (release manifest: withheld)
                return []
            return self._search_parallel_rows(con, query, match, limit, direction, cleared_ids)

    def _search_parallel_rows(self, con: sqlite3.Connection, query: str, match: str, limit: int, direction: str | None,
                              cleared_ids: frozenset[str] | None) -> list[dict[str, Any]]:
        limit = min(max(limit, 1), 50)
        forms = exact_forms(query)
        match_expression = f"{PARALLEL_FTS_COLUMN[direction]} : ({match})" if direction else match
        whole_words = fts_match(query, prefix=False)
        exact_expression = f"{PARALLEL_FTS_COLUMN[direction]} : ({whole_words})" if direction else whole_words
        exact_forms_params = (*forms, *forms) if direction is None else tuple(forms)
        if cleared_ids is None:
            exact = con.execute(
                PARALLEL_EXACT_SQL[direction], (exact_expression, *exact_forms_params, limit)
            ).fetchall()
        else:
            exact = con.execute(
                PARALLEL_EXACT_SQL[direction].replace(
                    " ORDER BY", " AND CAST(p.id AS TEXT) IN (SELECT value FROM json_each(?)) ORDER BY", 1),
                (exact_expression, *exact_forms_params, json.dumps(sorted(cleared_ids)), limit),
            ).fetchall()
        remaining = limit - len(exact)
        fts_rows: list[sqlite3.Row] = []
        if remaining > 0:
            exact_ids = {row["id"] for row in exact}
            placeholders = ",".join("?" for _ in exact_ids) or "NULL"
            sql = f"""
                SELECT p.*
                FROM parallel_fts
                JOIN parallel_sentences p ON p.id = parallel_fts.rowid
                WHERE parallel_fts MATCH ?
                  AND p.quality_score >= 0.5
            """
            params: list[Any] = [match_expression]
            if exact_ids:
                sql += f" AND p.id NOT IN ({placeholders})"
                params.extend(exact_ids)
            if cleared_ids is not None:
                sql += " AND CAST(p.id AS TEXT) IN (SELECT value FROM json_each(?))"
                params.append(json.dumps(sorted(cleared_ids)))
            # Closest first: the shortest sentence on the searched side, then the best text match.
            sql += f" ORDER BY length(p.{PARALLEL_LENGTH_COLUMN[direction]}), bm25(parallel_fts), p.id LIMIT ?"
            params.append(remaining)
            fts_rows = con.execute(sql, params).fetchall()
        return [self._present_pair(row, exact=row["id"] in {r["id"] for r in exact}) for row in [*exact, *fts_rows]]

    def _present_entry(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        data = row_to_dict(row)
        if not data:
            return None
        if data.get("zomi") is not None or data.get("definition_en") is not None:
            # 50K Translation Master: Zomi equivalents kept whole, plus an English definition.
            zomi, definition, definition_language = data.get("zomi"), data.get("definition_en"), "en"
        else:
            zomi, definition = split_zomi_definition(data["definition"])
            definition_language = "ctd"
        return {
            "id": data["id"],
            "english": data["source_word"],
            "source_word": data["source_word"],
            "normalized_word": data["normalized_word"],
            "language": data["language"],
            "dialect": data["dialect"],
            "part_of_speech": data["part_of_speech"],
            "part_of_speech_full": data["part_of_speech_full"],
            "zomi": zomi,
            "definition": definition,
            "pronunciation": data["pronunciation"],
            "usage_notes": data["usage_notes"],
            "domain": data.get("domain"),
            "definition_language": definition_language,
            "source": data["source"],
            "source_reference": data["source_reference"],
            "confidence": data["confidence"],
            "verification_status": data["verification_status"],
            "verified": data["verification_status"] == "verified",
            "flagged": bool(data["flagged"]),
            "suggested_correction": data["suggested_correction"] or None,
            "letter": data["letter"],
            "version": data["version"],
        }

    def _present_pair(self, row: sqlite3.Row, *, exact: bool) -> dict[str, Any]:
        flags = json.loads(row["quality_flags"] or "[]")
        return {
            "id": row["id"],
            "source": "parallel_corpus",
            "english": row["normalized_source_text"],
            "zomi": row["normalized_target_text"],
            "raw_english": row["raw_source_text"],
            "raw_zomi": row["raw_target_text"],
            "model": row["model"],
            "source_reference": row["source_reference"],
            "quality_score": row["quality_score"],
            "quality_flags": flags,
            "verified": bool(row["verified"]),
            "dataset_split": row["dataset_split"],
            "exact": exact,
            "label": (
                "Machine-translated example, approved by Zomi reviewers"
                if row["verified"]
                else "Machine-translated example (unverified)"
            ),
        }


@lru_cache(maxsize=1)
def get_engine() -> LanguageEngine:
    return LanguageEngine(get_settings().language_db)
