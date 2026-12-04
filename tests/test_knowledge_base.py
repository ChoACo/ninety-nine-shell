from __future__ import annotations

import sqlite3

from core.knowledge_base import VALID_IMAGE_TYPES, KnowledgeBase
from core.models import STANDARD_SHOT_TYPES, ProductItem


def test_brand_match_cache_and_legacy_anchor_does_not_change_market_price(tmp_path):
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    knowledge.upsert_brand("N1KE", "NIKE / 나이키", "상의", 30_000)

    match = knowledge.match_brand(["RN 56323", "N1KE SPORTSWEAR"])

    assert match is not None
    assert match["canonical_brand"] == "NIKE / 나이키"
    assert match["category_default"] == "상의"
    assert knowledge.apply_price_anchor(9_000, "NIKE / 나이키", "상의") == 9_000
    assert knowledge.apply_price_anchor(9_000_000, "NIKE / 나이키", "상의") == 9_000_000


def test_feedback_upserts_product_history(tmp_path):
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    item = ProductItem(
        image_paths=[],
        brand="Levi's",
        category="하의",
        style_code="501-0000",
        title="리바이스 501 데님",
        sale_price=59_000,
        hashtags=["리바이스", "데님"],
        description="실측 확인",
    )

    product_key = knowledge.learn_user_feedback(item)
    cached = knowledge.get_cached_product("Levi's", "하의", "501-0000")

    assert cached is not None
    assert cached["product_key"] == product_key
    assert cached["confirmed_price"] == 59_000
    assert cached["hashtags"] == ["리바이스", "데님"]

    item.sale_price = 62_000
    knowledge.learn_user_feedback(item)
    assert (
        knowledge.get_cached_product("Levi's", "하의", "501-0000")["confirmed_price"]
        == 62_000
    )


def test_feedback_keeps_history_without_applying_existing_brand_floor(tmp_path):
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    knowledge.upsert_brand("나이키", "나이키", "상의", 35_000)
    item = ProductItem(
        image_paths=[],
        brand="나이키",
        category="상의",
        style_code="DX1234",
        title="나이키 맨투맨",
        sale_price=29_000,
    )

    knowledge.learn_user_feedback(item)

    assert knowledge.apply_price_anchor(20_000, "나이키", "상의") == 20_000
    assert knowledge.get_cached_product("나이키", "상의", "DX1234")[
        "confirmed_price"
    ] == 29_000


def test_feedback_without_style_code_uses_feature_hash(tmp_path):
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    first = {
        "brand": "Test Brand",
        "category": "상의",
        "title": "울 집업 니트",
        "description": "회색",
        "sale_price": 20_000,
    }
    second = {**first, "title": "코튼 후드", "description": "검정"}

    assert knowledge.learn_user_feedback(first) != knowledge.learn_user_feedback(second)


def test_boundary_feedback_exact_decisions_and_transition_learning(tmp_path):
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    hashes = ["a", "b", "c", "d"]
    types = ["FRONT", "DETAIL", "TAG", "FRONT"]

    learned_count = knowledge.learn_boundary_feedback(
        hashes,
        types,
        {2},
        image_paths=["a.jpg", "b.jpg", "c.jpg", "d.jpg"],
    )
    decisions = knowledge.get_learned_boundary_decisions(hashes, types)

    assert learned_count == 3
    assert decisions == {0: False, 1: False, 2: True}


def test_image_classification_cache_uses_file_identity(tmp_path):
    path = tmp_path / "front.jpg"
    path.write_bytes(b"test")
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    stat = path.stat()
    knowledge.cache_image_classification(
        image_hash="hash-front",
        image_path=path,
        file_size=stat.st_size,
        file_mtime_ns=stat.st_mtime_ns,
        shot_type="FRONT",
        confidence=0.98,
        model="openai/gpt-4o-mini",
    )

    cached = knowledge.get_cached_image_classification(
        path,
        file_size=stat.st_size,
        file_mtime_ns=stat.st_mtime_ns,
    )

    assert cached is not None
    assert cached["shot_type"] == "FRONT"
    assert cached["source"] == "local_image_cache"


def test_image_classification_cache_accepts_all_lookbook_types(tmp_path):
    assert VALID_IMAGE_TYPES == {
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
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    for index, shot_type in enumerate(STANDARD_SHOT_TYPES):
        path = tmp_path / f"{index}.jpg"
        path.write_bytes(shot_type.encode())
        stat = path.stat()
        knowledge.cache_image_classification(
            image_hash=f"hash-{index}",
            image_path=path,
            file_size=stat.st_size,
            file_mtime_ns=stat.st_mtime_ns,
            shot_type=f"  {shot_type.lower()}  ",
            confidence=0.9,
            model="test",
        )
        cached = knowledge.get_cached_image_classification(
            path,
            file_size=stat.st_size,
            file_mtime_ns=stat.st_mtime_ns,
        )
        assert cached is not None
        assert cached["shot_type"] == shot_type


def test_unknown_is_cached_and_unsupported_type_falls_back_without_crashing(
    tmp_path, caplog
):
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    unknown = tmp_path / "unknown.jpg"
    unknown.write_bytes(b"unknown")
    stat = unknown.stat()
    knowledge.cache_image_classification(
        image_hash="hash-unknown",
        image_path=unknown,
        file_size=stat.st_size,
        file_mtime_ns=stat.st_mtime_ns,
        shot_type=" unknown ",
        confidence=0.4,
        model="test",
    )
    cached = knowledge.get_cached_image_classification(
        unknown,
        file_size=stat.st_size,
        file_mtime_ns=stat.st_mtime_ns,
    )
    assert cached is not None
    assert cached["shot_type"] == "UNKNOWN"

    unsupported = tmp_path / "unsupported.jpg"
    unsupported.write_bytes(b"unsupported")
    stat = unsupported.stat()
    with caplog.at_level("WARNING"):
        knowledge.cache_image_classification(
            image_hash="hash-unsupported",
            image_path=unsupported,
            file_size=stat.st_size,
            file_mtime_ns=stat.st_mtime_ns,
            shot_type=" UNSUPPORTED_TYPE ",
            confidence=0.4,
            model="test",
        )
    cached = knowledge.get_cached_image_classification(
        unsupported,
        file_size=stat.st_size,
        file_mtime_ns=stat.st_mtime_ns,
    )
    assert cached is not None
    assert cached["shot_type"] == "ETC"
    assert "UNSUPPORTED_TYPE" in caplog.text


def test_legacy_three_type_cache_schema_is_migrated_without_data_loss(tmp_path):
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE image_classification_cache (
                image_hash TEXT PRIMARY KEY,
                image_path TEXT NOT NULL,
                file_size INTEGER NOT NULL DEFAULT 0,
                file_mtime_ns INTEGER NOT NULL DEFAULT 0,
                shot_type TEXT NOT NULL
                    CHECK (shot_type IN ('FRONT', 'DETAIL', 'TAG')),
                confidence REAL NOT NULL DEFAULT 0.0,
                model TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO image_classification_cache VALUES "
            "('legacy', 'legacy.jpg', 10, 20, 'TAG', 0.8, 'old', 'now')"
        )

    knowledge = KnowledgeBase(db_path)
    cached = knowledge.get_cached_image_classification(
        tmp_path / "legacy.jpg",
        file_size=10,
        file_mtime_ns=20,
        image_hash="legacy",
    )
    assert cached is not None
    assert cached["shot_type"] == "TAG"

    knowledge.cache_image_classification(
        image_hash="back",
        image_path=tmp_path / "back.jpg",
        file_size=1,
        file_mtime_ns=2,
        shot_type="BACK",
        confidence=1,
        model="new",
    )
