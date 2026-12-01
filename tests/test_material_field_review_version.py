from company_bid.pipeline import _version


def test_the_field_review_module_changes_the_node_fingerprint():
    without = _version("models.py", "review_document.py")
    with_module = _version("models.py", "review_document.py", "material_field_review.py")
    assert without != with_module
