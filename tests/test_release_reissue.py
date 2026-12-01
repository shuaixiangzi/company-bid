"""Release-package admission: an authenticated N6-only reissue of a frozen run."""

from copy import deepcopy

import pytest

from company_bid.models import DocumentPackage
from company_bid.release_reissue import (ReleaseReissueError, build_package, package_digest, record_for_child,
                                         verify_package)
from company_bid.runtime import ConfigurationChangedError, Executor, NodeSpec
from company_bid.sample import create_synthetic_sample
from company_bid.storage import LocalStore

RENDER = "N6"
_PACKAGE = None


def _package(tmp_path):
    from test_rendering import package_for

    return package_for(create_synthetic_sample(tmp_path / "input"))


def _nodes(render_version="render-v1", *, extra_prefix_version=None):
    def bootstrap(ctx, value):
        return {"fixture_hash": "h", "steps": [ctx.node_key]}

    def advance(ctx, value):
        return {**value, "steps": [*value["steps"], ctx.node_key]}

    def check(ctx, value):
        return {**advance(ctx, value), "package": _PACKAGE.model_dump(mode="json"), "validation": {}}

    def render(ctx, value):
        DocumentPackage.model_validate(value["package"])
        return {**advance(ctx, value), "files": {"bid_docx": ctx.store_bytes("bid.docx", b"docx")}}

    specs = [NodeSpec("N0", "v0", bootstrap), NodeSpec("N1", "v1", advance), NodeSpec("N2", "v2", advance),
             NodeSpec("N3", "v3", advance), NodeSpec("N4", "v4", advance), NodeSpec("N5", "v5", check),
             NodeSpec(RENDER, render_version, render)]
    if extra_prefix_version is not None:
        specs[2] = NodeSpec("N2", extra_prefix_version, advance)
    return specs


def _reissued_executor(store, child):
    executor = Executor(store.root, _nodes(child["node_manifest"][-1]["version"]), child["execution_config"])
    executor.apply_inherited_prefix(child["release_reissue"]["inherited_prefix"])
    return executor


@pytest.fixture()
def parent(tmp_path):
    global _PACKAGE
    _PACKAGE = _package(tmp_path)
    store = LocalStore(tmp_path / "runtime")
    executor = Executor(store.root, _nodes(), {"pipeline": "prepared", "debug_capture": True})
    run_id = executor.create_run({"prepared": {"fixture": True}})
    executor.execute(run_id)
    return store, run_id


def _admit(store, parent_id, package, *, render_version="render-v2", config=None):
    config = config or {"pipeline": "prepared", "debug_capture": True}
    executor = Executor(store.root, _nodes(render_version), config)
    verified = verify_package(store, package, executor._manifest())
    executor.apply_inherited_prefix(verified["inherited_prefix"])
    child_id = executor.fork(parent_id, RENDER, execution_config=config,
                             prefix_manifest=store.read_state(parent_id)["node_manifest"])
    child = store.read_state(child_id)
    child["fork_reason"] = "release_reissue"
    child["release_reissue"] = record_for_child(verified)
    store.write_state(child)
    return child_id, verified


def _package_for(store, parent_id, *, render_version="render-v2"):
    manifest = Executor(store.root, _nodes(render_version), {"pipeline": "prepared"})._manifest()
    return build_package(store, parent_id, manifest)


def test_only_the_renderer_runs_again_and_the_prefix_keeps_its_producer_identity(parent):
    store, parent_id = parent
    package = _package_for(store, parent_id)
    child_id, verified = _admit(store, parent_id, package)
    parent_state = store.read_state(parent_id)
    child = store.read_state(child_id)
    assert [node["version"] for node in child["node_manifest"][:-1]] == \
           [node["version"] for node in parent_state["node_manifest"][:-1]]
    assert child["node_manifest"][-1]["version"] == "render-v2"
    assert child["nodes"][-1]["status"] == "pending" and child["cursor"] == 6
    final = _reissued_executor(store, child).execute(child_id)
    assert final["status"] == "succeeded"
    assert final["nodes"][-1]["version"] == "render-v2"
    assert all(node["status"] == "succeeded" for node in final["nodes"])
    assert verified["package_sha256"] == package["package_sha256"]
    assert [node["reused_from_run_id"] for node in final["nodes"][:-1]] == [parent_id] * 6


def test_a_changed_renderer_after_the_package_was_built_is_rejected(parent):
    store, parent_id = parent
    package = _package_for(store, parent_id)
    with pytest.raises(ReleaseReissueError) as error:
        verify_package(store, package, Executor(store.root, _nodes("render-v3"), {"pipeline": "prepared"})._manifest())
    assert error.value.code == "RELEASE_PACKAGE_CODE_CHANGED"


def test_a_resigned_package_that_names_another_parent_is_rejected(parent):
    store, parent_id = parent
    package = _package_for(store, parent_id)
    altered = deepcopy(package)
    altered["parent"]["run_id"] = "3" * 32
    altered["package_sha256"] = package_digest(altered)
    with pytest.raises(ReleaseReissueError) as error:
        verify_package(store, altered, Executor(store.root, _nodes("render-v2"), {"pipeline": "prepared"})._manifest())
    assert error.value.code == "RELEASE_PARENT_MISSING"


def test_a_resigned_package_with_another_n5_hash_is_rejected(parent):
    store, parent_id = parent
    package = _package_for(store, parent_id)
    altered = deepcopy(package)
    altered["n5"]["checkpoint_sha256"] = "7" * 64
    altered["package_sha256"] = package_digest(altered)
    with pytest.raises(ReleaseReissueError) as error:
        verify_package(store, altered, Executor(store.root, _nodes("render-v2"), {"pipeline": "prepared"})._manifest())
    assert error.value.code == "RELEASE_N5_FILE_CHANGED"


def test_a_tampered_checkpoint_file_is_rejected(parent):
    store, parent_id = parent
    package = _package_for(store, parent_id)
    state = store.read_state(parent_id)
    path = store.resolve(state["nodes"][-2]["output_ref"]["path"])
    original = path.read_bytes()
    try:
        path.write_bytes(original.replace(b'"data"', b'"DATA"', 1))
        with pytest.raises(ReleaseReissueError) as error:
            verify_package(store, package,
                           Executor(store.root, _nodes("render-v2"), {"pipeline": "prepared"})._manifest())
        assert error.value.code in {"RELEASE_N5_FILE_CHANGED", "RELEASE_PARENT_PREFIX_FILE_CHANGED"}
    finally:
        path.write_bytes(original)


def test_a_prefix_manifest_from_another_run_is_rejected(parent):
    store, parent_id = parent
    package = _package_for(store, parent_id)
    executor = Executor(store.root, _nodes("render-v2"), {"pipeline": "prepared", "debug_capture": True})
    verified = verify_package(store, package, executor._manifest())
    executor.apply_inherited_prefix(verified["inherited_prefix"])
    drifted = deepcopy(store.read_state(parent_id)["node_manifest"])
    drifted[2]["version"] = "b" * 64
    with pytest.raises(ConfigurationChangedError):
        executor.fork(parent_id, RENDER, execution_config={"pipeline": "prepared", "debug_capture": True},
                      prefix_manifest=drifted)


def test_an_ordinary_fork_still_rejects_a_prefix_from_other_code(parent):
    store, parent_id = parent
    executor = Executor(store.root, _nodes("render-v2", extra_prefix_version="z" * 64),
                        {"pipeline": "prepared", "debug_capture": True})
    with pytest.raises(ConfigurationChangedError):
        executor.fork(parent_id, RENDER, execution_config={"pipeline": "prepared", "debug_capture": True})


def test_the_child_record_is_rebuilt_on_resume_and_a_forged_prefix_fails(parent):
    store, parent_id = parent
    package = _package_for(store, parent_id)
    child_id, verified = _admit(store, parent_id, package)
    child = store.read_state(child_id)
    forged = {**child, "release_reissue": {**child["release_reissue"],
                                           "inherited_prefix": [dict(item, version="f" * 64)
                                                                for item in verified["inherited_prefix"]]}}
    store.write_state(forged)
    with pytest.raises(ConfigurationChangedError):
        _reissued_executor(store, forged).execute(child_id)

