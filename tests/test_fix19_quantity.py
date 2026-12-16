from company_bid.platform.tender_unpack import _check_cross_file_qty_conflicts


def test_short_item_tail_filtered_unit_conflict_is_reported():
    conflicts = _check_cross_file_qty_conflicts([
        ("招标文件.txt", "main", "| 防腐工程 | 100 | 米 |"),
        ("附件清单.xlsx", "attachment", "| 防腐工程 | 1 | 套 |"),
    ])
    assert len(conflicts) == 1
    assert conflicts[0]["kind"] == "unit_conflict"
    assert conflicts[0]["title"] == "跨文件计量单位不一致：防腐工程"


def test_short_item_uses_full_name_to_avoid_near_name_merge():
    conflicts = _check_cross_file_qty_conflicts([
        ("招标文件.txt", "main", "| 防腐工程 | 10 | 米 |"),
        ("附件一.xlsx", "attachment", "| 防腐 | 5 | 套 |"),
        ("附件二.xlsx", "attachment", "| 防腐施工 | 3 | 套 |"),
    ])
    assert conflicts == []


def test_quantity_numeric_format_normalization_is_preserved():
    same_value = _check_cross_file_qty_conflicts([
        ("招标文件.txt", "main", "| 防腐工程 | 10 | 米 |"),
        ("附件清单.xlsx", "attachment", "| 防腐工程 | 10.0 | 米 |"),
    ])
    assert same_value == []

    different_value = _check_cross_file_qty_conflicts([
        ("招标文件.txt", "main", "| 防腐工程 | 10 | 米 |"),
        ("附件清单.xlsx", "attachment", "| 防腐工程 | 10.5 | 米 |"),
    ])
    assert len(different_value) == 1
    assert different_value[0]["kind"] == "qty_conflict"


def test_same_item_name_in_different_attachments_is_detected():
    conflicts = _check_cross_file_qty_conflicts([
        ("附件一.xlsx", "attachment", "| 防腐工程 | 10 | 米 |"),
        ("附件二.xlsx", "attachment", "| 防腐工程 | 20 | 米 |"),
    ])
    assert len(conflicts) == 1
    assert conflicts[0]["kind"] == "qty_conflict"
    assert conflicts[0]["title"] == "跨文件工程量数值不一致：防腐工程"


def test_same_filename_duplicate_qty_conflict_is_detected_with_ordinals():
    conflicts = _check_cross_file_qty_conflicts([
        ("补遗.txt", "attachment", "| 防腐工程 | 10 | 套 |"),
        ("补遗.txt", "attachment", "| 防腐工程 | 20 | 套 |"),
    ])
    assert len(conflicts) == 1
    assert conflicts[0]["kind"] == "qty_conflict"
    assert conflicts[0]["title"] == "跨文件工程量数值不一致：防腐工程"
    assert "《补遗.txt（第1份）》为 10 套" in conflicts[0]["detail"]
    assert "《补遗.txt（第2份）》为 20 套" in conflicts[0]["detail"]


def test_same_filename_duplicate_unit_conflict_is_detected_with_ordinals():
    conflicts = _check_cross_file_qty_conflicts([
        ("补遗.txt", "attachment", "| 防腐工程 | 10 | 套 |"),
        ("补遗.txt", "attachment", "| 防腐工程 | 20 | 米 |"),
    ])
    assert len(conflicts) == 1
    assert conflicts[0]["kind"] == "unit_conflict"
    assert conflicts[0]["title"] == "跨文件计量单位不一致：防腐工程"
    assert "《补遗.txt（第1份）》为 10 套" in conflicts[0]["detail"]
    assert "《补遗.txt（第2份）》为 20 米" in conflicts[0]["detail"]


def test_distinct_filenames_keep_original_detail_format():
    conflicts = _check_cross_file_qty_conflicts([
        ("main.txt", "main", "| 防腐工程 | 10 | 米 |"),
        ("附件清单.xlsx", "attachment", "| 防腐工程 | 20 | 米 |"),
    ])
    assert len(conflicts) == 1
    assert "《main.txt》为 10 米" in conflicts[0]["detail"]
    assert "《附件清单.xlsx》为 20 米" in conflicts[0]["detail"]
    assert "第1份" not in conflicts[0]["detail"]
