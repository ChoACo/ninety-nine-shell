from __future__ import annotations

import hashlib
from contextlib import contextmanager
import json
import logging
import re
import sqlite3
import sys
import threading
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, ClassVar, cast

from core.models import normalize_shot_type

LOGGER = logging.getLogger(__name__)
VALID_IMAGE_TYPES = {
    "FRONT",
    "BACK",
    "UPPER",
    "DETAIL",
    "DEFECT",
    "TAG",
    "CARE_LABEL",
    "ETC",
    "UNKNOWN",
}


def _default_db_path() -> Path:
    if getattr(sys, "frozen", False):
        base_dir = Path(sys.executable).resolve().parent
    else:
        base_dir = Path(__file__).resolve().parents[1]
    return base_dir / "data" / "app_knowledge.db"


DEFAULT_DB_PATH = _default_db_path()


class KnowledgeBase:
    """Thread-safe-by-design SQLite cache and feedback learning engine.

    Connections are intentionally short lived. A ``KnowledgeBase`` instance can
    therefore be used by several QRunnable jobs without sharing sqlite handles.
    """

    _schema_lock: ClassVar[threading.RLock] = threading.RLock()
    _initialized_paths: ClassVar[set[Path]] = set()

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._schema_lock:
            if (
                self.db_path not in self._initialized_paths
                or not self.db_path.is_file()
            ):
                self._initialize_schema()
                self._initialized_paths.add(self.db_path)

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.db_path, timeout=30.0)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 30000")
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize_schema(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS vision_result_cache (
                    cache_key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS brands (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    raw_text_pattern TEXT NOT NULL COLLATE NOCASE,
                    canonical_brand TEXT NOT NULL,
                    category_default TEXT NOT NULL DEFAULT '',
                    price_anchor_floor INTEGER NOT NULL DEFAULT 0
                        CHECK (price_anchor_floor >= 0),
                    UNIQUE(raw_text_pattern, canonical_brand, category_default)
                );

                CREATE INDEX IF NOT EXISTS idx_brands_canonical_category
                    ON brands(canonical_brand COLLATE NOCASE, category_default);

                CREATE TABLE IF NOT EXISTS product_history (
                    product_key TEXT PRIMARY KEY,
                    brand TEXT NOT NULL,
                    category TEXT NOT NULL,
                    style_code TEXT NOT NULL DEFAULT '',
                    title_template TEXT NOT NULL DEFAULT '',
                    avg_price INTEGER NOT NULL DEFAULT 0 CHECK (avg_price >= 0),
                    confirmed_price INTEGER NOT NULL DEFAULT 0
                        CHECK (confirmed_price >= 0),
                    hashtags TEXT NOT NULL DEFAULT '[]',
                    description TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_product_lookup
                    ON product_history(
                        brand COLLATE NOCASE,
                        category COLLATE NOCASE,
                        style_code COLLATE NOCASE
                    );

                CREATE TABLE IF NOT EXISTS image_classification_cache (
                    image_hash TEXT PRIMARY KEY,
                    image_path TEXT NOT NULL,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    file_mtime_ns INTEGER NOT NULL DEFAULT 0,
                    shot_type TEXT NOT NULL
                        CHECK (shot_type IN (
                            'FRONT', 'BACK', 'UPPER', 'DETAIL', 'DEFECT',
                            'TAG', 'CARE_LABEL', 'ETC', 'UNKNOWN'
                        )),
                    confidence REAL NOT NULL DEFAULT 0.0,
                    rotation_degrees INTEGER NOT NULL DEFAULT 0,
                    rotation_confidence REAL NOT NULL DEFAULT 0.0,
                    model TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_image_classification_path
                    ON image_classification_cache(
                        image_path COLLATE NOCASE,
                        file_size,
                        file_mtime_ns
                    );

                CREATE TABLE IF NOT EXISTS boundary_history (
                    after_image_hash TEXT NOT NULL,
                    before_image_hash TEXT NOT NULL,
                    after_image_path TEXT NOT NULL DEFAULT '',
                    before_image_path TEXT NOT NULL DEFAULT '',
                    after_shot_type TEXT NOT NULL,
                    before_shot_type TEXT NOT NULL,
                    is_cut INTEGER NOT NULL CHECK (is_cut IN (0, 1)),
                    confirmation_count INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(after_image_hash, before_image_hash)
                );

                CREATE INDEX IF NOT EXISTS idx_boundary_pattern
                    ON boundary_history(after_shot_type, before_shot_type, is_cut);
                """
            )
            self._migrate_image_classification_cache(connection)
            self._ensure_orientation_cache_columns(connection)

    @staticmethod
    def _ensure_orientation_cache_columns(connection: sqlite3.Connection) -> None:
        columns = {
            str(row["name"])
            for row in connection.execute(
                "PRAGMA table_info(image_classification_cache)"
            ).fetchall()
        }
        if "rotation_degrees" not in columns:
            connection.execute(
                "ALTER TABLE image_classification_cache "
                "ADD COLUMN rotation_degrees INTEGER NOT NULL DEFAULT 0"
            )
        if "rotation_confidence" not in columns:
            connection.execute(
                "ALTER TABLE image_classification_cache "
                "ADD COLUMN rotation_confidence REAL NOT NULL DEFAULT 0.0"
            )

    @staticmethod
    def _migrate_image_classification_cache(
        connection: sqlite3.Connection,
    ) -> None:
        """Upgrade the legacy 3/4-type CHECK constraint without losing cache rows."""

        row = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'image_classification_cache'"
        ).fetchone()
        schema_sql = str(row["sql"] if row is not None else "").upper()
        if all(f"'{shot_type}'" in schema_sql for shot_type in VALID_IMAGE_TYPES):
            return

        connection.execute("DROP INDEX IF EXISTS idx_image_classification_path")
        connection.execute(
            "ALTER TABLE image_classification_cache "
            "RENAME TO image_classification_cache_legacy"
        )
        connection.execute(
            """
            CREATE TABLE image_classification_cache (
                image_hash TEXT PRIMARY KEY,
                image_path TEXT NOT NULL,
                file_size INTEGER NOT NULL DEFAULT 0,
                file_mtime_ns INTEGER NOT NULL DEFAULT 0,
                shot_type TEXT NOT NULL CHECK (shot_type IN (
                    'FRONT', 'BACK', 'UPPER', 'DETAIL', 'DEFECT',
                    'TAG', 'CARE_LABEL', 'ETC', 'UNKNOWN'
                )),
                confidence REAL NOT NULL DEFAULT 0.0,
                model TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        legacy_rows = connection.execute(
            "SELECT * FROM image_classification_cache_legacy"
        ).fetchall()
        connection.executemany(
            """
            INSERT INTO image_classification_cache(
                image_hash, image_path, file_size, file_mtime_ns,
                shot_type, confidence, model, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    legacy["image_hash"],
                    legacy["image_path"],
                    legacy["file_size"],
                    legacy["file_mtime_ns"],
                    normalize_shot_type(legacy["shot_type"]),
                    legacy["confidence"],
                    legacy["model"],
                    legacy["updated_at"],
                )
                for legacy in legacy_rows
            ],
        )
        connection.execute("DROP TABLE image_classification_cache_legacy")
        connection.execute(
            """
            CREATE INDEX idx_image_classification_path
            ON image_classification_cache(
                image_path COLLATE NOCASE, file_size, file_mtime_ns
            )
            """
        )

    @staticmethod
    def _normalize(value: object) -> str:
        text = unicodedata.normalize("NFKC", str(value or "")).casefold()
        return re.sub(r"[^0-9a-z가-힣]+", "", text)

    @classmethod
    def make_product_key(cls, brand: str, category: str, style_code: str = "") -> str:
        normalized = "|".join(
            (
                cls._normalize(brand),
                cls._normalize(category),
                cls._normalize(style_code),
            )
        )
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def upsert_brand(
        self,
        raw_text_pattern: str,
        canonical_brand: str,
        category_default: str = "",
        price_anchor_floor: int = 0,
    ) -> None:
        raw_text_pattern = raw_text_pattern.strip()
        canonical_brand = canonical_brand.strip()
        if not raw_text_pattern or not canonical_brand:
            raise ValueError("브랜드 패턴과 정식 브랜드명은 비어 있을 수 없습니다.")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO brands(
                    raw_text_pattern, canonical_brand, category_default, price_anchor_floor
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(raw_text_pattern, canonical_brand, category_default)
                DO UPDATE SET price_anchor_floor = MAX(
                    brands.price_anchor_floor,
                    excluded.price_anchor_floor
                )
                """,
                (
                    raw_text_pattern,
                    canonical_brand,
                    category_default.strip(),
                    max(0, int(price_anchor_floor or 0)),
                ),
            )

    def match_brand(self, ocr_text_list: Iterable[str]) -> dict[str, Any] | None:
        """Return the best local brand match, or ``None`` when API fallback is needed."""

        normalized_ocr = [self._normalize(text) for text in ocr_text_list]
        normalized_ocr = [text for text in normalized_ocr if len(text) >= 2]
        if not normalized_ocr:
            return None

        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT raw_text_pattern, canonical_brand, category_default,
                       price_anchor_floor
                FROM brands
                ORDER BY length(raw_text_pattern) DESC
                """
            ).fetchall()

        best: tuple[float, sqlite3.Row, str] | None = None
        for row in rows:
            pattern = self._normalize(row["raw_text_pattern"])
            if len(pattern) < 2:
                continue
            for ocr_text in normalized_ocr:
                if pattern in ocr_text or (len(ocr_text) >= 3 and ocr_text in pattern):
                    score = 1.0 if pattern == ocr_text else 0.96
                else:
                    score = SequenceMatcher(None, pattern, ocr_text).ratio()
                if score >= 0.84 and (best is None or score > best[0]):
                    best = (score, row, ocr_text)

        if best is None:
            return None
        score, row, matched_text = best
        return {
            "canonical_brand": row["canonical_brand"],
            "category_default": row["category_default"],
            "price_anchor_floor": row["price_anchor_floor"],
            "matched_text": matched_text,
            "confidence": round(score, 3),
            "source": "local_brand_cache",
        }

    def get_cached_product(
        self, brand: str, category: str, style_code: str
    ) -> dict[str, Any] | None:
        product_key = self.make_product_key(brand, category, style_code)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM product_history WHERE product_key = ?", (product_key,)
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        try:
            result["hashtags"] = json.loads(result["hashtags"])
        except (TypeError, json.JSONDecodeError):
            result["hashtags"] = self._parse_hashtags(result.get("hashtags", ""))
        result["source"] = "local_product_cache"
        return result

    def get_vision_result(self, cache_key: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT payload FROM vision_result_cache WHERE cache_key = ?", (cache_key,)).fetchone()
        if row is None:
            return None
        try:
            value = json.loads(row["payload"])
        except (TypeError, json.JSONDecodeError):
            return None
        required = {"brand", "size", "category", "analysis_source", "description"}
        return value if isinstance(value, dict) and required <= value.keys() else None

    def cache_vision_result(self, cache_key: str, result: Mapping[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute("INSERT OR REPLACE INTO vision_result_cache(cache_key,payload,updated_at) VALUES (?,?,?)",
                               (cache_key, json.dumps(dict(result), ensure_ascii=False), datetime.now(timezone.utc).isoformat()))

    def get_cached_image_classification(
        self,
        image_path: str | Path,
        *,
        file_size: int,
        file_mtime_ns: int,
        image_hash: str = "",
    ) -> dict[str, Any] | None:
        """Return a cached AI shot type without opening unchanged image bytes."""

        normalized_path = str(Path(image_path).expanduser().resolve())
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM image_classification_cache
                WHERE image_path = ? COLLATE NOCASE
                  AND file_size = ?
                  AND file_mtime_ns = ?
                ORDER BY (model = 'manual-hotkey') DESC, updated_at DESC
                LIMIT 1
                """,
                (normalized_path, int(file_size), int(file_mtime_ns)),
            ).fetchone()
            if row is None and image_hash:
                row = connection.execute(
                    "SELECT * FROM image_classification_cache WHERE image_hash = ?",
                    (image_hash,),
                ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["source"] = "local_image_cache"
        return result

    def cache_image_classification(
        self,
        *,
        image_hash: str,
        image_path: str | Path,
        file_size: int,
        file_mtime_ns: int,
        shot_type: object,
        confidence: float,
        model: str,
        rotation_degrees: int = 0,
        rotation_confidence: float = 0.0,
    ) -> None:
        raw_type = str(shot_type or "").strip()
        normalized_type = normalize_shot_type(shot_type)
        raw_key = (
            raw_type.rsplit(".", 1)[-1]
            .upper()
            .replace("-", "_")
            .replace(" ", "_")
        )
        if normalized_type == "ETC" and raw_key not in {"ETC", "OTHER"}:
            LOGGER.warning(
                "지원하지 않는 사진 유형 '%s'을(를) ETC로 대체합니다.",
                raw_type or "<empty>",
            )
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO image_classification_cache(
                    image_hash, image_path, file_size, file_mtime_ns,
                    shot_type, confidence, rotation_degrees,
                    rotation_confidence, model, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(image_hash) DO UPDATE SET
                    image_path = excluded.image_path,
                    file_size = excluded.file_size,
                    file_mtime_ns = excluded.file_mtime_ns,
                    shot_type = excluded.shot_type,
                    confidence = excluded.confidence,
                    rotation_degrees = excluded.rotation_degrees,
                    rotation_confidence = excluded.rotation_confidence,
                    model = excluded.model,
                    updated_at = excluded.updated_at
                """,
                (
                    image_hash,
                    str(Path(image_path).expanduser().resolve()),
                    int(file_size),
                    int(file_mtime_ns),
                    normalized_type,
                    max(0.0, min(1.0, float(confidence))),
                    int(rotation_degrees or 0) % 360,
                    max(0.0, min(1.0, float(rotation_confidence or 0.0))),
                    model.strip(),
                    updated_at,
                ),
            )

    def learn_boundary_feedback(
        self,
        image_hashes: Iterable[str],
        shot_types: Iterable[str],
        cut_after_indices: Iterable[int],
        *,
        image_paths: Iterable[str] | None = None,
    ) -> int:
        """Persist every adjacent Cut/Merge decision from a confirmed timeline."""

        hashes = list(image_hashes)
        types = [str(value).upper() for value in shot_types]
        paths = list(image_paths or ("" for _ in hashes))
        if len(hashes) != len(types) or len(paths) != len(hashes):
            raise ValueError("경계 학습 입력의 이미지 수가 일치하지 않습니다.")
        cuts = {int(index) for index in cut_after_indices}
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        learned = 0
        with self._connect() as connection:
            for index in range(len(hashes) - 1):
                if not hashes[index] or not hashes[index + 1]:
                    continue
                is_cut = int(index in cuts)
                connection.execute(
                    """
                    INSERT INTO boundary_history(
                        after_image_hash, before_image_hash,
                        after_image_path, before_image_path,
                        after_shot_type, before_shot_type,
                        is_cut, confirmation_count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(after_image_hash, before_image_hash) DO UPDATE SET
                        after_image_path = excluded.after_image_path,
                        before_image_path = excluded.before_image_path,
                        after_shot_type = excluded.after_shot_type,
                        before_shot_type = excluded.before_shot_type,
                        confirmation_count = CASE
                            WHEN boundary_history.is_cut = excluded.is_cut
                            THEN boundary_history.confirmation_count + 1
                            ELSE 1
                        END,
                        is_cut = excluded.is_cut,
                        updated_at = excluded.updated_at
                    """,
                    (
                        hashes[index],
                        hashes[index + 1],
                        paths[index],
                        paths[index + 1],
                        types[index],
                        types[index + 1],
                        is_cut,
                        updated_at,
                    ),
                )
                learned += 1
        return learned

    def get_learned_boundary_decisions(
        self,
        image_hashes: Iterable[str],
        shot_types: Iterable[str],
    ) -> dict[int, bool]:
        """Return exact decisions first, then stable transition patterns."""

        hashes = list(image_hashes)
        types = [str(value).upper() for value in shot_types]
        if len(hashes) != len(types):
            raise ValueError("경계 조회 입력의 이미지 수가 일치하지 않습니다.")
        decisions: dict[int, bool] = {}
        with self._connect() as connection:
            pattern_rows = connection.execute(
                """
                SELECT after_shot_type, before_shot_type, is_cut,
                       SUM(confirmation_count) AS votes
                FROM boundary_history
                GROUP BY after_shot_type, before_shot_type, is_cut
                """
            ).fetchall()
            pattern_votes: dict[tuple[str, str], dict[bool, int]] = {}
            for row in pattern_rows:
                pair = (row["after_shot_type"], row["before_shot_type"])
                pattern_votes.setdefault(pair, {})[bool(row["is_cut"])] = int(
                    row["votes"]
                )

            for index in range(len(hashes) - 1):
                exact = connection.execute(
                    """
                    SELECT is_cut FROM boundary_history
                    WHERE after_image_hash = ? AND before_image_hash = ?
                    """,
                    (hashes[index], hashes[index + 1]),
                ).fetchone()
                if exact is not None:
                    decisions[index] = bool(exact["is_cut"])
                    continue
                votes = pattern_votes.get((types[index], types[index + 1]), {})
                total = sum(votes.values())
                if total < 3:
                    continue
                preferred, count = max(votes.items(), key=lambda item: item[1])
                if count / total >= 0.8:
                    decisions[index] = preferred
        return decisions

    @staticmethod
    def _to_mapping(product_item: object) -> dict[str, Any]:
        if isinstance(product_item, Mapping):
            return dict(product_item)
        if is_dataclass(product_item):
            return asdict(cast(Any, product_item))
        values: dict[str, Any] = {}
        for key in (
            "product_key",
            "brand",
            "category",
            "style_code",
            "title",
            "title_template",
            "sale_price",
            "avg_price",
            "confirmed_price",
            "hashtags",
            "description",
            "ocr_texts",
        ):
            if hasattr(product_item, key):
                values[key] = getattr(product_item, key)
        return values

    @staticmethod
    def _parse_hashtags(value: object) -> list[str]:
        if isinstance(value, str):
            return [
                part.lstrip("#").strip()
                for part in re.split(r"[,\s]+", value)
                if part.strip()
            ]
        if isinstance(value, Iterable):
            return [
                str(part).lstrip("#").strip() for part in value if str(part).strip()
            ]
        return []

    def learn_user_feedback(self, product_item: object) -> str:
        """Persist the user's final edits and return the stable product key."""

        item = self._to_mapping(product_item)
        brand = str(item.get("brand") or "").strip()
        category = str(item.get("category") or "기타").strip()
        style_code = str(item.get("style_code") or "").strip()
        if not brand:
            raise ValueError("학습하려면 브랜드가 필요합니다.")

        title = str(item.get("title_template") or item.get("title") or "").strip()
        if not style_code:
            features = f"{title}|{item.get('description') or ''}"
            style_code = (
                f"AUTO-{hashlib.sha256(features.encode('utf-8')).hexdigest()[:16]}"
            )
        product_key = str(item.get("product_key") or "").strip()
        if not product_key:
            product_key = self.make_product_key(brand, category, style_code)
        confirmed_price = max(
            0, int(item.get("confirmed_price") or item.get("sale_price") or 0)
        )
        avg_price = max(0, int(item.get("avg_price") or confirmed_price))
        hashtags = self._parse_hashtags(item.get("hashtags", []))
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO product_history(
                    product_key, brand, category, style_code, title_template,
                    avg_price, confirmed_price, hashtags, description, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_key) DO UPDATE SET
                    brand = excluded.brand,
                    category = excluded.category,
                    style_code = excluded.style_code,
                    title_template = excluded.title_template,
                    avg_price = excluded.avg_price,
                    confirmed_price = excluded.confirmed_price,
                    hashtags = excluded.hashtags,
                    description = excluded.description,
                    updated_at = excluded.updated_at
                """,
                (
                    product_key,
                    brand,
                    category,
                    style_code,
                    title,
                    avg_price,
                    confirmed_price,
                    json.dumps(hashtags, ensure_ascii=False),
                    str(item.get("description") or "").strip(),
                    updated_at,
                ),
            )

        self.upsert_brand(brand, brand, category, 0)
        normalized_brand = self._normalize(brand)
        for raw_text in self._parse_hashtags(item.get("ocr_texts", [])):
            normalized_raw = self._normalize(raw_text)
            similarity = SequenceMatcher(None, normalized_raw, normalized_brand).ratio()
            if normalized_brand in normalized_raw or similarity >= 0.65:
                self.upsert_brand(raw_text, brand, category, 0)
        return product_key

    def _price_anchor(self, brand: str, category: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT price_anchor_floor
                FROM brands
                WHERE canonical_brand = ? COLLATE NOCASE
                  AND (category_default = ? COLLATE NOCASE OR category_default = '')
                ORDER BY CASE WHEN category_default = ? COLLATE NOCASE THEN 0 ELSE 1 END,
                         price_anchor_floor DESC
                LIMIT 1
                """,
                (brand.strip(), category.strip(), category.strip()),
            ).fetchone()
        return int(row["price_anchor_floor"]) if row else 0

    def apply_price_anchor(
        self, scraped_avg_price: float | None, brand: str, category: str
    ) -> int:
        """Compatibility shim that preserves pure market pricing without anchors."""

        del brand, category
        try:
            price = round(float(scraped_avg_price or 0))
        except (TypeError, ValueError, OverflowError):
            price = 0
        return max(0, price)
