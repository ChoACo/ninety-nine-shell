from __future__ import annotations

import zipfile
from xml.etree import ElementTree as ET

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill
from PIL import Image

from core.exporter import (
    CATEGORY_ID_MAP,
    DATA_START_ROW,
    KIDS_CATEGORY_ID_MAP,
    WOMEN_CATEGORY_ID_MAP,
    default_template_path,
    export_bunjang_excel,
    resolve_category_id,
)
from core.catalog_categories import BUNJANG_LEAVES_BY_ID
from core.models import ImageType, ProductImage, ProductItem


def _product(tmp_path, name: str, price: int, **updates) -> ProductItem:
    values = {
        "image_paths": [
            str(tmp_path / f"{name}-front.jpg"),
            str(tmp_path / f"{name}-back.jpg"),
        ],
        "title": name,
        "brand": "테스트 브랜드",
        "category": "아우터 > 재킷",
        "size": "L (100)",
        "vintage_era": "90s 빈티지",
        "condition": "사용감 적음",
        "sale_price": price,
        "description": "상태가 좋은 빈티지 재킷입니다.",
        "hashtags": ["빈티지", "재킷", "남성아우터", "데일리룩", "세컨핸드"],
        "style_code": "JK-101",
        "shipping_fee_included": False,
    }
    values.update(updates)
    return ProductItem(**values)


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        ("남성의류 > 패딩/다운", 320300300),
        ("아우터 > 코트", 320300100),
        ("아우터 > 재킷", 320300400),
        ("아우터 > 바람막이", 320300200),
        ("상의 > 가디건", 320300600),
        ("상의 > 후드/집업", 320210600),
        ("상의 > 맨투맨/스웨트셔츠", 320210500),
        ("상의 > 니트/스웨터", 320210700),
        ("상의 > 셔츠/남방", 320210400),
        ("상의 > 반팔 티셔츠", 320210100),
        ("상의 > 긴팔 티셔츠", 320210200),
        ("하의 > 데님팬츠", 320120600),
        ("하의 > 슬랙스/팬츠", 320120200),
        ("하의 > 트레이닝/조거", 320120300),
        ("하의 > 반바지", 320120700),
        ("분류 불명", 320500999),
    ],
)
def test_category_id_mapping(category, expected):
    assert resolve_category_id(category) == expected


def test_category_map_contains_all_official_ids():
    assert set(CATEGORY_ID_MAP.values()) == {
        320300300,
        320300100,
        320300200,
        320300400,
        320300600,
        320300500,
        320210600,
        320210500,
        320210700,
        320210400,
        320210100,
        320210200,
        320210300,
        320120100,
        320120200,
        320120300,
        320120600,
        320120700,
        320120999,
        320400,
        320500100,
        320500200,
        320500999,
    }


def test_public_category_maps_only_reference_official_leaf_ids():
    for mapping in (CATEGORY_ID_MAP, WOMEN_CATEGORY_ID_MAP, KIDS_CATEGORY_ID_MAP):
        assert set(mapping.values()) <= set(BUNJANG_LEAVES_BY_ID)


def test_export_places_values_at_official_a_to_ai_columns(tmp_path):
    long_title = "[L] 테스트 브랜드 빈티지 자켓 " + "아주긴상품명" * 5
    product = _product(
        tmp_path,
        long_title,
        45_000,
        hashtags=["빈티지", "재킷", "남성아우터", "데일리룩", "세컨핸드", "초과태그"],
    )
    progress: list[int] = []

    output = export_bunjang_excel(
        [product], tmp_path / "result", progress_callback=progress.append
    )
    workbook = load_workbook(output)
    sheet = workbook.active

    assert output.suffix == ".xlsx"
    assert DATA_START_ROW == 6
    assert len(sheet["A6"].value) <= 40
    assert sheet["B6"].value == 320300400
    assert sheet["C6"].value is None
    assert sheet["D6"].value == "L"
    assert sheet["E6"].value is None
    assert sheet["W6"].value == 3
    assert 10 <= len(sheet["X6"].value) <= 2_000
    assert sheet["Y6"].value == 45_000
    assert sheet["Y6"].number_format == "#,##0"
    assert sheet["Z6"].value == "별도"
    assert sheet["AA6"].value == 3_500
    assert sheet["AA6"].number_format == "#,##0"
    assert sheet["AB6"].value is None
    assert sheet["AC6"].value is None
    assert sheet["AD6"].value == "불가능"
    assert sheet["AE6"].value is None
    assert sheet["AF6"].value is None
    assert sheet["AG6"].value == "#빈티지 #재킷 #남성아우터 #데일리룩 #세컨핸드"
    assert all(len(tag.lstrip("#")) <= 9 for tag in sheet["AG6"].value.split())
    assert sheet["AH6"].value == f"{long_title}-front.jpg, {long_title}-back.jpg"
    assert sheet["AI6"].value == 1
    assert progress[-1] == 100
    workbook.close()


def test_default_official_template_rows_one_to_five_are_unchanged(tmp_path):
    source = load_workbook(default_template_path())
    source_sheet = source.active
    expected = [
        (
            source_sheet.cell(row, column).value,
            source_sheet.cell(row, column).style_id,
            source_sheet.cell(row, column).number_format,
        )
        for row in range(1, 6)
        for column in range(1, source_sheet.max_column + 1)
    ]
    source.close()

    output = export_bunjang_excel(
        [_product(tmp_path, "공식 템플릿 검증", 35_000)],
        tmp_path / "official-template-output.xlsx",
    )
    exported = load_workbook(output)
    sheet = exported.active
    actual = [
        (
            sheet.cell(row, column).value,
            sheet.cell(row, column).style_id,
            sheet.cell(row, column).number_format,
        )
        for row in range(1, 6)
        for column in range(1, sheet.max_column + 1)
    ]

    assert actual == expected
    assert sheet["A6"].value == "공식 템플릿 검증"
    exported.close()


def test_export_ignores_legacy_derivatives_after_atomic_studio_swap(tmp_path):
    front = tmp_path / "front.jpg"
    detail = tmp_path / "detail.jpg"
    tag = tmp_path / "care-tag.jpg"
    legacy_studio = tmp_path / "front_studio.jpg"
    for path in (front, detail, tag, legacy_studio):
        Image.new("RGB", (40, 40), "gray").save(path)
    product = _product(tmp_path, "studio", 45_000, image_paths=[])
    product.set_images(
        [
            ProductImage(str(front), ImageType.FRONT),
            ProductImage(str(legacy_studio), ImageType.FRONT),
            ProductImage(str(detail), ImageType.DETAIL),
            ProductImage(str(tag), ImageType.CARE_LABEL),
        ]
    )

    output = export_bunjang_excel([product], tmp_path / "studio.xlsx")
    workbook = load_workbook(output, read_only=True)
    sheet = workbook.active

    assert sheet["AH6"].value == "front.jpg, detail.jpg, care-tag.jpg"
    workbook.close()


def test_export_uses_original_images_when_studio_preference_is_disabled(tmp_path):
    front = tmp_path / "front.jpg"
    Image.new("RGB", (40, 40), "gray").save(front)
    product = _product(tmp_path, "original", 45_000, image_paths=[])
    product.set_images([ProductImage(str(front), ImageType.FRONT)])

    output = export_bunjang_excel(
        [product],
        tmp_path / "original.xlsx",
        prefer_studio_images=False,
    )
    workbook = load_workbook(output, read_only=True)

    assert workbook.active["AH6"].value == "front.jpg"
    workbook.close()


def test_export_sorts_photos_by_shot_priority_after_main_image(tmp_path):
    paths = {
        "front": tmp_path / "01-front.jpg",
        "back": tmp_path / "02-back.jpg",
        "detail_a": tmp_path / "03-logo.jpg",
        "detail_b": tmp_path / "04-defect.jpg",
        "neck": tmp_path / "05-neck-tag.jpg",
        "care": tmp_path / "06-care-label.jpg",
    }
    for path in paths.values():
        Image.new("RGB", (40, 40), "gray").save(path)
    product = _product(tmp_path, "역할 순서", 45_000, image_paths=[])
    product.set_images(
        [
            ProductImage(str(paths["care"]), ImageType.CARE_LABEL),
            ProductImage(str(paths["detail_b"]), ImageType.DETAIL),
            ProductImage(str(paths["back"]), ImageType.BACK),
            ProductImage(str(paths["neck"]), ImageType.NECK_TAG),
            ProductImage(str(paths["front"]), ImageType.FRONT),
            ProductImage(str(paths["detail_a"]), ImageType.DETAIL),
        ]
    )

    output = export_bunjang_excel([product], tmp_path / "ordered-images.xlsx")
    workbook = load_workbook(output, read_only=True)

    assert workbook.active["AH6"].value == (
        "01-front.jpg, 02-back.jpg, 04-defect.jpg, "
        "03-logo.jpg, 05-neck-tag.jpg, 06-care-label.jpg"
    )
    workbook.close()


def test_bottom_size_uses_e_column_and_official_shipping_defaults(tmp_path):
    product = _product(
        tmp_path,
        "데님 팬츠",
        39_000,
        category="하의 > 데님/청바지",
        size="32인치",
        condition="사용감 없음",
        shipping_fee_included=True,
    )

    output = export_bunjang_excel([product], tmp_path / "bottom.xlsx")
    workbook = load_workbook(output)
    sheet = workbook.active

    assert sheet["B6"].value == 320120600
    assert sheet["D6"].value is None
    assert sheet["E6"].value == "32"
    assert sheet["W6"].value == 2
    assert sheet["Z6"].value == "별도"
    assert sheet["AA6"].value == 3_500
    assert sheet["AB6"].value is None
    assert sheet["AC6"].value is None
    assert sheet["AD6"].value == "불가능"
    assert sheet["AE6"].value is None
    assert sheet["AF6"].value is None
    workbook.close()


def test_shipping_and_direct_trade_defaults_apply_to_every_product_row(tmp_path):
    products = [
        _product(tmp_path, "첫 번째 상품", 35_000),
        _product(tmp_path, "두 번째 상품", 42_000),
    ]

    output = export_bunjang_excel(products, tmp_path / "shipping-defaults.xlsx")
    workbook = load_workbook(output, read_only=True)
    sheet = workbook.active

    for row_number in (6, 7):
        assert sheet.cell(row_number, 26).value == "별도"
        assert sheet.cell(row_number, 27).value == 3_500
        assert sheet.cell(row_number, 28).value is None
        assert sheet.cell(row_number, 29).value is None
        assert sheet.cell(row_number, 30).value == "불가능"
        assert sheet.cell(row_number, 31).value is None
        assert sheet.cell(row_number, 32).value is None

    workbook.close()


def test_bunjang_enumerated_text_is_written_as_excel_shared_strings(tmp_path):
    output = export_bunjang_excel(
        [_product(tmp_path, "공유 문자열 상품", 35_000)],
        tmp_path / "shared-strings.xlsx",
    )
    namespace = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(output) as archive:
        worksheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        shared = ET.fromstring(archive.read("xl/sharedStrings.xml"))
        strings = [
            "".join(node.text or "" for node in item.findall(".//x:t", namespace))
            for item in shared.findall("x:si", namespace)
        ]

        for reference, expected in (("Z6", "별도"), ("AD6", "불가능")):
            cell = worksheet.find(f".//x:c[@r='{reference}']", namespace)
            assert cell is not None
            assert cell.get("t") == "s"
            value = cell.find("x:v", namespace)
            assert value is not None
            assert strings[int(value.text or "-1")] == expected

        shipping_fee = worksheet.find(".//x:c[@r='AA6']", namespace)
        assert shipping_fee is not None
        assert shipping_fee.get("t") == "n"
        value = shipping_fee.find("x:v", namespace)
        assert value is not None
        assert value.text == "3500"


@pytest.mark.parametrize("product_count", [1, 12])
def test_shared_string_metadata_and_indexes_match_actual_references(
    tmp_path, product_count
):
    products = [
        _product(tmp_path, f"공유 문자열 상품 {index}", 35_000 + index)
        for index in range(product_count)
    ]
    output = export_bunjang_excel(
        products, tmp_path / f"shared-string-integrity-{product_count}.xlsx"
    )
    namespace = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}

    with zipfile.ZipFile(output) as archive:
        shared = ET.fromstring(archive.read("xl/sharedStrings.xml"))
        shared_items = shared.findall("x:si", namespace)
        shared_texts = [
            "".join(node.text or "" for node in item.findall(".//x:t", namespace))
            for item in shared_items
        ]
        shared_cells = []
        for name in archive.namelist():
            if not name.startswith("xl/worksheets/") or not name.endswith(".xml"):
                continue
            worksheet = ET.fromstring(archive.read(name))
            shared_cells.extend(worksheet.findall(".//x:c[@t='s']", namespace))

        indexes = []
        for cell in shared_cells:
            value = cell.find("x:v", namespace)
            assert value is not None
            indexes.append(int(value.text or "-1"))

        assert int(shared.get("count", "-1")) == len(shared_cells)
        assert int(shared.get("uniqueCount", "-1")) == len(shared_items)
        assert len(shared_texts) == len(set(shared_texts))
        assert all(0 <= index < len(shared_items) for index in indexes)
        if product_count > 1:
            assert len(shared_cells) > len(shared_items)


@pytest.mark.parametrize("product_count", [1, 12])
def test_disabled_direct_trade_has_no_string_payload_in_ae_or_af(
    tmp_path, product_count
):
    products = [
        _product(
            tmp_path,
            f"직거래 비활성 상품 {index}",
            35_000 + index,
            direct_deal=True,
            direct_deal_region_id=913,
            direct_deal_place="저장되면 안 되는 장소",
        )
        for index in range(product_count)
    ]
    output = export_bunjang_excel(
        products, tmp_path / f"direct-trade-xml-{product_count}.xlsx"
    )
    namespace = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}

    with zipfile.ZipFile(output) as archive:
        worksheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        for row_number in range(DATA_START_ROW, DATA_START_ROW + product_count):
            for column in ("AE", "AF"):
                cell = worksheet.find(
                    f".//x:c[@r='{column}{row_number}']", namespace
                )
                if cell is None:
                    continue
                assert cell.get("t") not in {"s", "inlineStr", "str"}
                assert cell.find("x:v", namespace) is None
                assert cell.find("x:is", namespace) is None


def test_product_direct_deal_defaults_and_stale_opt_in_are_disabled(tmp_path):
    model_defaults = ProductItem(image_paths=[])
    assert model_defaults.exchange_allowed is False
    assert model_defaults.shipping_fee_included is False
    assert model_defaults.direct_deal is False
    assert model_defaults.direct_deal_region_id is None
    assert model_defaults.direct_deal_place == ""

    default_product = _product(tmp_path, "직거래 기본 상품", 39_000)
    assert default_product.direct_deal is False
    assert default_product.direct_deal_region_id is None

    stale_enabled_product = _product(
        tmp_path,
        "과거 직거래 가능 상품",
        41_000,
        direct_deal=True,
        direct_deal_region_id=913,
        direct_deal_place="과거 저장 장소",
    )
    output = export_bunjang_excel(
        [default_product, stale_enabled_product], tmp_path / "direct-deal.xlsx"
    )
    workbook = load_workbook(output, read_only=True)
    sheet = workbook.active

    assert (sheet["AD6"].value, sheet["AE6"].value, sheet["AF6"].value) == (
        "불가능",
        None,
        None,
    )
    assert (sheet["AD7"].value, sheet["AE7"].value, sheet["AF7"].value) == (
        "불가능",
        None,
        None,
    )
    workbook.close()


def test_women_skirt_uses_bottom_column_and_preserves_unlisted_size(tmp_path):
    product = _product(
        tmp_path,
        "버버리 여성 스커트",
        49_000,
        gender_target="WOMEN",
        category="여성의류 > 미디 스커트",
        size="66",
    )

    output = export_bunjang_excel([product], tmp_path / "women.xlsx")
    workbook = load_workbook(output, read_only=True)
    sheet = workbook.active
    assert sheet["B6"].value == WOMEN_CATEGORY_ID_MAP["여성의류 미디 스커트"]
    assert str(sheet["B6"].value).startswith("310")
    assert sheet["D6"].value is None
    assert sheet["E6"].value == "기타"
    assert "66" in sheet["X6"].value
    workbook.close()


def test_kids_use_real_leaf_and_no_adult_size_option(tmp_path):
    product = _product(
        tmp_path,
        "폴로 키즈 셔츠",
        29_000,
        gender_target="KIDS",
        category="남주니어 셔츠",
        size="140",
    )

    output = export_bunjang_excel([product], tmp_path / "kids.xlsx")
    workbook = load_workbook(output, read_only=True)
    sheet = workbook.active
    assert sheet["B6"].value == KIDS_CATEGORY_ID_MAP["남주니어 셔츠"]
    assert str(sheet["B6"].value).startswith("500")
    assert sheet["D6"].value is None
    assert "140" in sheet["X6"].value
    assert sheet["E6"].value is None
    workbook.close()


def test_unisex_uses_mens_category_and_bottom_e_column(tmp_path):
    product = _product(
        tmp_path,
        "공용 데님",
        35_000,
        gender_target="UNISEX",
        category="하의 > 데님/청바지",
        size="32",
    )

    output = export_bunjang_excel([product], tmp_path / "unisex.xlsx")
    workbook = load_workbook(output, read_only=True)
    sheet = workbook.active
    assert sheet["B6"].value == 320120600
    assert sheet["D6"].value is None
    assert sheet["E6"].value == "32"
    workbook.close()


@pytest.mark.parametrize(
    ("condition", "code"),
    [("새상품", 1), ("사용감 없음", 2), ("사용감 적음", 3), ("사용감 많음", 4)],
)
def test_condition_code_mapping(tmp_path, condition, code):
    product = _product(tmp_path, condition, 20_000, condition=condition)
    output = export_bunjang_excel([product], tmp_path / f"condition-{code}.xlsx")
    workbook = load_workbook(output, read_only=True)
    assert workbook.active["W6"].value == code
    workbook.close()


def test_only_selected_products_are_exported_from_row_six(tmp_path):
    first = _product(tmp_path, "첫 상품", 30_000)
    second = _product(tmp_path, "둘째 상품", 40_000)

    output = export_bunjang_excel(
        [first, second],
        tmp_path / "selected.xlsx",
        selected_product_ids=[second.id],
    )
    workbook = load_workbook(output, read_only=True)
    sheet = workbook.active

    assert sheet.max_row == 6
    assert sheet["A6"].value == "둘째 상품"
    assert sheet["A7"].value is None
    workbook.close()


def test_template_rows_one_to_five_and_row_six_style_are_preserved(tmp_path):
    template = tmp_path / "official-template.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "업로드양식"
    for row in range(1, 6):
        for column in range(1, 36):
            cell = sheet.cell(row, column, f"안내-{row}-{column}")
            cell.fill = PatternFill("solid", fgColor=f"{row:02X}{column:02X}AA")
    sheet["A4"] = "공식 예시 상품 1"
    sheet["A5"] = "공식 예시 상품 2"
    sheet["A6"] = "기존 상품"
    sheet["A6"].fill = PatternFill("solid", fgColor="FFF2CC")
    sheet["A7"] = "삭제되어야 할 예전 상품"
    header_snapshot = [
        (sheet.cell(row, column).value, sheet.cell(row, column).fill.fgColor.rgb)
        for row in range(1, 6)
        for column in range(1, 36)
    ]
    workbook.save(template)
    workbook.close()

    product = _product(tmp_path, "새 상품", 51_000)
    output = export_bunjang_excel(
        [product], tmp_path / "templated.xlsx", template_path=template
    )
    exported = load_workbook(output)
    result = exported.active
    exported_snapshot = [
        (result.cell(row, column).value, result.cell(row, column).fill.fgColor.rgb)
        for row in range(1, 6)
        for column in range(1, 36)
    ]

    assert result.title == "업로드양식"
    assert exported_snapshot == header_snapshot
    assert result["A4"].value == "공식 예시 상품 1"
    assert result["A5"].value == "공식 예시 상품 2"
    assert result["A6"].value == "새 상품"
    assert result["A6"].fill.fgColor.rgb == "00FFF2CC"
    assert result["Z6"].value == "별도"
    assert result["AA6"].value == 3_500
    assert result["AD6"].value == "불가능"
    assert result["AE6"].value is None
    assert result["AF6"].value is None
    assert result["A7"].value is None
    exported.close()


def test_formula_like_text_is_safe_and_title_remains_within_40_chars(tmp_path):
    product = _product(tmp_path, "=HYPERLINK(" + "X" * 60, 10_000)
    product.description = "=SUM(1,2) 위험한 설명입니다."
    output = export_bunjang_excel([product], tmp_path / "safe.xlsx")
    workbook = load_workbook(output, data_only=False)

    assert workbook.active["A6"].value.startswith("'=")
    assert len(workbook.active["A6"].value) <= 40
    assert workbook.active["X6"].data_type != "f"
    assert "=SUM(1,2)" in workbook.active["X6"].value
    workbook.close()


def test_short_description_is_padded_and_zero_price_stays_zero(tmp_path):
    product = _product(tmp_path, "가격 검토 상품", 0, description="짧음")
    product.recommended_price = 49_000

    output = export_bunjang_excel([product], tmp_path / "zero-price.xlsx")
    workbook = load_workbook(output, data_only=False)

    assert len(workbook.active["X6"].value) >= 10
    assert workbook.active["Y6"].value == 0
    assert workbook.active["Y6"].number_format == "#,##0"
    workbook.close()


def test_export_requires_confirmation_of_unreviewed_condition(tmp_path):
    import pytest
    product = _product(tmp_path, '상태 미확인', 25000, condition='확인 필요')
    with pytest.raises(ValueError, match='상품 상태'):
        export_bunjang_excel([product], tmp_path / 'unreviewed.xlsx')


@pytest.mark.parametrize('size', ['확인바람', '확인 바람', '확인 필요', '확인필요', '확인요망'])
@pytest.mark.parametrize('category,column', [('상의 > 셔츠', 'D6'), ('하의 > 팬츠', 'E6')])
def test_unconfirmed_sizes_export_as_other(tmp_path, size, category, column):
    product = _product(tmp_path, f'[{size}] 테스트 상품', 25000, size=size, category=category)
    path = tmp_path / 'other-size.xlsx'
    export_bunjang_excel([product], path)
    workbook = load_workbook(path)
    assert workbook.active[column].value == '기타'
    assert workbook.active['A6'].value.startswith('[기타]')
    assert '사이즈: 기타' in workbook.active['X6'].value
    assert product.size == size
    workbook.close()


def test_accessories_do_not_export_unknown_size_markers(tmp_path):
    product = _product(
        tmp_path, "[확인 필요] 버버리 백팩", 25_000,
        category="백팩", size="확인 필요",
        description="사이즈: 기타\n표기 사이즈: 기타\n확인 필요\n가죽 백팩입니다.",
    )
    output = export_bunjang_excel([product], tmp_path / "accessory.xlsx")
    sheet = load_workbook(output).active
    assert "기타" not in sheet["A6"].value
    assert "확인 필요" not in sheet["A6"].value
    assert sheet["D6"].value is None and sheet["E6"].value is None
    assert "사이즈: 기타" not in sheet["X6"].value
    assert "표기 사이즈: 기타" not in sheet["X6"].value
    assert "확인 필요" not in sheet["X6"].value


def test_export_strips_xml_illegal_control_characters(tmp_path):
    product = _product(
        tmp_path,
        "제어문자 상품",
        30_000,
        description="정상 설명입니다.\x0c추가\x00 설명\x0b입니다.",
    )
    output = export_bunjang_excel([product], tmp_path / "control-characters.xlsx")
    workbook = load_workbook(output, read_only=True)
    description = workbook.active["X6"].value
    assert description
    assert not any(character in description for character in ("\x00", "\x0b", "\x0c"))
    workbook.close()


@pytest.mark.parametrize("size", ["ONE SIZE", "FREE/F"])
def test_free_size_aliases_export_as_official_free(tmp_path, size):
    product = _product(
        tmp_path,
        f"프리 사이즈 {size}",
        20_000,
        category="상의 > 셔츠",
        size=size,
    )
    output = export_bunjang_excel([product], tmp_path / f"free-{size.replace('/', '-')}.xlsx")
    workbook = load_workbook(output, read_only=True)
    assert workbook.active["D6"].value == "Free"
    workbook.close()


def test_export_rejects_empty_selection_with_clear_error(tmp_path):
    with pytest.raises(ValueError, match="내보낼 상품이 없습니다"):
        export_bunjang_excel([], tmp_path / "empty.xlsx")
