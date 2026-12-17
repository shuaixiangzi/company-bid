import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRONTEND_SRC = ROOT / "frontend" / "src"
BACKEND_PLATFORM_DIR = ROOT / "src" / "company_bid" / "platform"
BACKEND_TARGET_FILES = (
    "final_bid_audit.py",
    "standalone_bid_audit.py",
    "final_bid_ai_review.py",
    "delivery_tools.py",
)

# 仅拦截对整份成果作绝对承诺的用户提示，不限制“该项校验通过”等单项技术验证
ABSOLUTE_PROMISE = re.compile(
    r"(?<![不非未无])保证(?:完全)?通过|(?<![不非未无])确保(?:完全)?通过|包(?:过|通过)|(?:完全|全部|100%)\s*通过"
    r"|(?<![不非未无])(?:保证|确保|承诺)[^，。；\n]{0,10}(?:通过|中标|包过)"
    r"|(?:建议)?(?:可)?直接(?:交标|投标|递交)|直接交标"
    r"|(?:建议)?(?:可)?放心(?:交标|投标|递交)|可放心交标|放心交标|放心投标"
    r"|体检全部通过|体检全部合格|全部体检通过"
    r"|交付级\s*PDF"
    r"|零泄露(?:硬校验|预检|前置闸门|校验|保障|承诺|保证|兜底)"
    r"|(?:承诺|保证|确保|做到)[^，。；\n]{0,8}零泄露"
    r"|(?:可)?放心下载|无任何风险|零风险|绝对安全|万无一失"
    r"|(?:一定|肯定)(?:能)?(?:通过|中标)|(?:可)?包中标",
    re.IGNORECASE,
)

# 提示词中对模型的禁止性指令行（如“严禁承诺零泄露硬校验”）不算用户文案
PROHIBITION_INSTRUCTION = re.compile(
    r"(?:禁止|严禁|不得|不可|不要|切勿|请勿|避免|杜绝|绝不)[^。；;\n]{0,30}"
    r"(?:保证|确保|承诺|打包票|通过|中标|交标|投标|递交|零泄露|零风险|硬校验|绝对|风险)"
)


def test_no_absolute_delivery_promise_copy():
    violations = []
    files = sorted(
        p for p in FRONTEND_SRC.rglob("*")
        if p.is_file() and p.suffix in {".vue", ".ts"}
    )
    assert files, f"未找到待检查的前端源码：{FRONTEND_SRC}"
    for path in files:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip().startswith(("//", "/*", "*")):
                continue
            match = ABSOLUTE_PROMISE.search(line)
            if match:
                rel = path.relative_to(FRONTEND_SRC)
                violations.append(f"{rel}:{lineno}: {match.group(0)}")
    assert not violations, "发现绝对承诺类用户提示，应改为中性辅助表述：" + "; ".join(violations)


def test_no_absolute_delivery_promise_copy_in_backend():
    violations = []
    for name in BACKEND_TARGET_FILES:
        path = BACKEND_PLATFORM_DIR / name
        assert path.is_file(), f"未找到待检查的后端源码：{path}"
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if PROHIBITION_INSTRUCTION.search(line):
                continue
            match = ABSOLUTE_PROMISE.search(line)
            if match:
                rel = path.relative_to(ROOT)
                violations.append(f"{rel}:{lineno}: {match.group(0)}")
    assert not violations, "后端用户文案发现绝对承诺或零泄露硬校验承诺：" + "; ".join(violations)


FORBIDDEN_PACKAGED_DELIVERY_WORDING = (
    "交标成品",
    "已刷目录定稿",
    "_交付版.pdf",
    "交付版 PDF",
    "交付/瘦身成品",
    "压缩交付文件",
)


def test_no_packaged_delivery_wording_in_app_code():
    violations = []
    targets = [
        *(p for p in sorted(FRONTEND_SRC.rglob("*")) if p.is_file() and p.suffix in {".vue", ".ts", ".js"}),
        *(p for p in sorted(BACKEND_PLATFORM_DIR.rglob("*.py")) if p.is_file()),
    ]
    assert targets, "未找到待检查的前后端应用源码"
    for path in targets:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "//", "/*", "*")):
                continue
            for wording in FORBIDDEN_PACKAGED_DELIVERY_WORDING:
                if wording in line:
                    violations.append(f"{path.relative_to(ROOT)}:{lineno}: {wording}")
    assert not violations, "前后端应用源码发现旧打包票或交付成品命名表述，应改为中性辅助表述：" + "; ".join(violations)


HIDDEN_COST_COPY_FILES = (
    "standalone_audit_progress.py",
    "standalone_bid_audit.py",
    "standalone_bid_audit_api.py",
    "bid_proof_auditor.py",
    "tender_unpack.py",
)
HIDDEN_COST_COPY_PHRASES = ("估算 ¥", "预计费用 ¥", "约 ¥0.")


def test_ocr_progress_keeps_cost_accounting_but_hides_copy():
    from company_bid.platform.standalone_audit_progress import (
        StandaloneAuditProgress,
        get_standalone_audit_progress,
    )

    owner = "hide-cost-test-user"
    progress_id = "hidecosttest001"
    tracker = StandaloneAuditProgress(owner, progress_id, run_ocr=True)
    tracker.update_ocr_progress(
        done=3,
        total=5,
        cached=1,
        estimated_cny=0.8048,
        engine_label="DeepSeek",
    )
    snap = get_standalone_audit_progress(owner, progress_id)
    assert snap is not None
    assert snap["ocr_estimated_cny"] == 0.8048
    assert "¥" not in snap["detail"]
    assert "估算" not in snap["detail"]
    ocr_step = next(step for step in snap["steps"] if step["key"] == "ocr")
    assert "¥" not in ocr_step["detail"]
    assert "估算" not in ocr_step["detail"]


def test_cost_estimates_hidden_from_user_progress_copy():
    violations = []
    for name in HIDDEN_COST_COPY_FILES:
        path = BACKEND_PLATFORM_DIR / name
        assert path.is_file(), f"未找到待检查的后端源码：{path}"
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            for wording in HIDDEN_COST_COPY_PHRASES:
                if wording in line:
                    violations.append(f"{path.relative_to(ROOT)}:{lineno}: {wording}")
    assert not violations, "后端用户进度/状态文案发现费用金额估算展示：" + "; ".join(violations)
