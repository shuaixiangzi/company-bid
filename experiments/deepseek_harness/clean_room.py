"""Pre-publish 'evaluator clean-room' semantic prose pass for semi-finished bids.

Instead of stacking brittle regexes for every possible phrasing of internal AI
commentary, this module extracts ONLY the AI-authored plain black-text ``p``
blocks (~50-80 short paragraphs, <3K chars) and runs one fast, bounded official
DeepSeek JSON call (thinking=disabled, ~3-5s, <0.01 CNY) from the perspective
of a bid evaluation committee member.

All returned actions pass strict deterministic safety invariants before being
applied:
  - Never touches cover, toc, cloned source_section/source_table/issued_form,
    tables, headings, scans, or pure highlighted TODO blocks.
  - Never drops or alters formal bidder commitment/signoff lines or existing
    [[link:...]]/[[page:...]]/【待办-P*】 anchors.
  - ``strip_clause`` only accepts strict deletion-only edits (zero newly
    invented characters, numbers, or dates).
  - ``wrap_todo`` emits valid red-on-yellow 【待办-P1/P2：...】 markers so
    Ctrl+F clearance catches 100% of internal reminders.
  - Gracefully skips in offline/test environments without API credentials and
    fails open on transport errors so bid delivery is never blocked.
"""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

_PROMPT_VERSION = "clean-room-v1"
_KEY_ENV = "COMPANY_BID_DEEPSEEK_API_KEY"
_ENABLE_ENV = "DSH_BID_CLEAN_ROOM"

_TODO_MARKER_RE = re.compile(r"【待办-P([0-3])(?:(?:-#(\d+))?\s*[:：]\s*[^【】\n]+|-#(\d+))】")
_REF_RE = re.compile(r"\[\[(?:page|link):[^\]]+\]\]")
_SUBSEQ_STRIP_RE = re.compile(r"[\s\u3000\u00a0，。；;、,.：:（）()【】\[\]“”\"'‘’\-—/／]+")

_PROTECTED_PREFIXES = (
    "致：",
    "致:",
    "响应人（盖章）",
    "响应人：",
    "响应人:",
    "投标人（盖章）",
    "投标人：",
    "投标人:",
    "供应商（盖章）",
    "供应商：",
    "承包商：",
    "法定代表人",
    "委托代理人",
    "特此承诺",
    "特此声明",
    "本项目不适用",
    "（本项目不适用）",
    "单位：",
    "单位:",
    "工程名称：",
    "项目名称：",
    "项目编号：",
)
_PROTECTED_DATE_RE = re.compile(r"^[_\s\u3000]*年[_\s\u3000]*月[_\s\u3000]*日[。.\s]*$")
_PROTECTED_COMMITMENT_RE = re.compile(
    r"^(?:我方|我公司|本公司)(?:参加|承诺|郑重承诺|确认|在此声明|保证|如(?:有幸)?(?:成交|中标)|愿做出)"
)

_SYSTEM_INSTRUCTIONS = """你是资深的招投标评标委员会审稿专家。下面是一份即将正式递交给采购人/评标委员会的《投标文件》中，AI 自行撰写的普通黑色正文段落（已排除招标原件克隆段、原表、标题和红字黄底【待办】块）。

请你严格站在**评标专家阅读正式投标文件**的视角，逐条挑出所有**不应该出现在正式投标黑字正文里**的段落。

必须识别并处理的 4 类问题：
1. **给内部同事/经办人/技术组看的话**（如“公司档案标注为……请经办按招标资格要求口径核对”“各要点对应的技术正文由技术组逐项编写”“均取自公司档案原件”“上表为招标文件原式”“页码自动生成”“供经办核实删留”等）。
2. **倒抄招标文件要求或“评审小组复核备注”进投标正文**（如“按采购公告2.3财务要求：响应人未被……”“采购公告2.4信誉要求：……（注：评审小组登录网站查询……）”“另：采购公告第2.1项要求……（注：评审小组登录天眼查复核）”等；注意区分：正式承诺函里以“我方承诺/1．我方未被……”口吻写出的条款是合法投标承诺，必须保留！）。
3. **纯扫描件前的冗余摘要行或章节导语**（当 next_type 为 group/evidence_card/image_grid 或章节为营业执照、资质、体系认证、财务审计、业绩扫描件、信誉截图时，扫描件前的“发包人：xxx；合同额xxx万元；合同签订年份：2025年。”、“证书编号：xxx；有效期至：xxx。对应采购公告2.2…”、“本部分按招标文件第X章要求附具原件扫描件”等均应删除，保持人工标书的极简风格）。
4. **黑字句内夹带内部解释或待办尾巴**（如“……前附表第12项金额与形式原文为空白（见【待办-P3-#3】），成交后按采购人通知办理”或句尾夹带“（均取自公司档案原件）”“对应采购公告2.2（1）资质要求…”）。

**严格禁止误删的正常投标正文（不要放进 actions）**：
- 正式承诺函/声明函的主体条款（致：采购人、我方参加……郑重承诺如下、编号承诺条文 1．2．3．、落款签章行）。
- 招标原件要求填写的简洁声明（如“我方以独立法人身份参加本项目响应，不组成联合体，本项不适用。”“本项目不适用。”）。
- 表格配套的正式单位说明或真实业务说明（如“单位：人”“注：此表未填写内容，视同响应人全部满足采购文件要求”）。

对需要处理的条目，只能选择以下 3 种动作之一：
- `drop`：纯内部旁白、倒抄招标条款/评委备注、或扫描件前的冗余摘要行/导语，直接删除。
- `wrap_todo`：包含对公司经办人或技术组**有实际价值的核对/补写提醒**（例如“请经办按招标资格要求口径核对项目经理业绩”“请技术组按要点逐项编写技术正文”），请整段改写为简洁的红字黄底待办提醒文本（放入 `todo_text`，不要自带【待办-P*：】外壳，由程序统一加壳），并指明 `todo_level`（1 或 2）。
- `strip_clause`：主体是合法正式投标黑字，仅夹带了少量内部括号/尾巴（例如“（均取自公司档案原件）”“对应采购公告2.2（1）资质要求（…）”），请给出删除该内部片段后的 `cleaned_text`；**严禁改写原句措辞或新增任何字词/数字，只能做纯删减**。

不需要改动的正常段落不要输出。仅输出符合 Schema 的单个 JSON 对象。"""


class CleanRoomAction(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=3, max_length=80)
    action: Literal["drop", "wrap_todo", "strip_clause"]
    reason: str = Field(min_length=2, max_length=120)
    todo_level: Literal[1, 2] = 2
    todo_text: str = Field(default="", max_length=200)
    cleaned_text: str = Field(default="", max_length=800)


class CleanRoomResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    actions: list[CleanRoomAction] = Field(default_factory=list, max_length=120)


def _is_pure_todo_paragraph(text: str) -> bool:
    if not _TODO_MARKER_RE.search(text):
        return False
    rest = _TODO_MARKER_RE.sub("", text)
    rest = re.sub(r"[\s\u3000\u00a0，。；;、,.：:（）()【】\[\]\-—]+", "", rest)
    return not rest


def _is_protected_formal_line(text: str) -> bool:
    s = text.strip()
    if not s:
        return True
    if any(s.startswith(prefix) for prefix in _PROTECTED_PREFIXES):
        return True
    if _PROTECTED_DATE_RE.fullmatch(s):
        return True
    if _PROTECTED_COMMITMENT_RE.match(s) and "请经办" not in s and "公司档案" not in s and "技术组" not in s:
        return True
    return False


def _is_ordered_deletion_only(original: str, cleaned: str) -> bool:
    """Verify ``cleaned`` is strictly shorter and only deletes characters from ``original``."""
    orig_s = original.strip()
    clean_s = cleaned.strip()
    if not clean_s or len(clean_s) >= len(orig_s):
        return False
    # Forbid dangling empty brackets introduced by careless stripping
    if re.search(r"（\s*(?:见)?\s*）|\(\s*(?:见)?\s*\)", clean_s):
        return False
    a = _SUBSEQ_STRIP_RE.sub("", orig_s)
    b = _SUBSEQ_STRIP_RE.sub("", clean_s)
    if not b or len(b) > len(a):
        return False
    it = iter(a)
    return all(ch in it for ch in b)


def _extract_existing_anchors(text: str) -> list[tuple[str, str]]:
    anchors: list[tuple[str, str]] = []
    for m in _TODO_MARKER_RE.finditer(text):
        lvl = m.group(1)
        num = m.group(2) or m.group(3) or ""
        anchors.append((lvl, num))
    return anchors


def extract_candidates(docs: dict[str, list[tuple[str, list[dict[str, Any]]]]]) -> list[dict[str, Any]]:
    """Extract AI-authored non-TODO black-text `p` blocks from `bid` chapters."""
    candidates: list[dict[str, Any]] = []
    for key, blocks in docs.get("bid", ()):
        if key in {"cover", "toc"}:
            continue
        last_heading = ""
        for idx, block in enumerate(blocks):
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in {"heading", "title"}:
                last_heading = str(block.get("text") or "").strip()[:80]
                continue
            if btype != "p":
                continue
            text = str(block.get("text") or "").strip()
            if not text or _is_pure_todo_paragraph(text) or _is_protected_formal_line(text):
                continue
            next_type = "end"
            if idx + 1 < len(blocks) and isinstance(blocks[idx + 1], dict):
                next_type = str(blocks[idx + 1].get("type") or "unknown")
            candidates.append({
                "id": f"{key}:{idx}",
                "chapter": key,
                "block_index": idx,
                "prev_heading": last_heading,
                "next_type": next_type,
                "text": text,
            })
    return candidates


def apply_actions(
    docs: dict[str, list[tuple[str, list[dict[str, Any]]]]],
    actions: list[dict[str, Any] | CleanRoomAction],
) -> tuple[dict[str, list[tuple[str, list[dict[str, Any]]]]], list[dict[str, Any]]]:
    """Deterministically validate and apply clean-room actions to a deep copy of `bid` chapters."""
    action_by_id: dict[str, dict[str, Any]] = {}
    for item in actions:
        row = item.model_dump() if isinstance(item, CleanRoomAction) else dict(item)
        cid = str(row.get("id") or "").strip()
        if cid and cid not in action_by_id:
            action_by_id[cid] = row

    if not action_by_id:
        return docs, []

    applied: list[dict[str, Any]] = []
    new_bid: list[tuple[str, list[dict[str, Any]]]] = []
    for key, blocks in docs.get("bid", ()):
        if key in {"cover", "toc"}:
            new_bid.append((key, list(blocks)))
            continue
        # Count total blocks so we never empty a chapter completely
        planned_drops: set[int] = set()
        replacements: dict[int, dict[str, Any]] = {}
        chapter_events: list[dict[str, Any]] = []

        for idx, block in enumerate(blocks):
            cid = f"{key}:{idx}"
            act = action_by_id.get(cid)
            if act is None or not isinstance(block, dict) or block.get("type") != "p":
                continue
            orig_text = str(block.get("text") or "").strip()
            if not orig_text or _is_pure_todo_paragraph(orig_text) or _is_protected_formal_line(orig_text):
                continue
            existing_refs = _REF_RE.findall(orig_text)
            existing_anchors = _extract_existing_anchors(orig_text)
            kind = act.get("action")
            reason = str(act.get("reason") or "")[:120]

            if kind == "drop":
                if existing_refs:
                    continue
                if existing_anchors:
                    # Preserve existing TODO anchor by converting to pure TODO instead of dropping it
                    lvl, num = existing_anchors[0]
                    clean_body = _TODO_MARKER_RE.sub("", orig_text).strip(" ；;，,。：:()（）")
                    clean_body = re.sub(r"[【】]", "", clean_body)[:160] or "经办核实此项并定稿前删除提示"
                    tag = f"【待办-P{lvl}-#{num}：{clean_body}】" if num else f"【待办-P{lvl}：{clean_body}】"
                    if _TODO_MARKER_RE.fullmatch(tag):
                        replacements[idx] = {**block, "text": tag}
                        chapter_events.append({
                            "id": cid, "action": "wrap_todo_preserve_anchor", "reason": reason,
                            "before": orig_text[:180], "after": tag[:180],
                        })
                    continue
                planned_drops.add(idx)
                chapter_events.append({
                    "id": cid, "action": "drop", "reason": reason,
                    "before": orig_text[:180], "after": "",
                })
            elif kind == "wrap_todo":
                if existing_refs:
                    continue
                body = str(act.get("todo_text") or "").strip()
                # Strip accidental outer marker if the LLM included one
                body = re.sub(r"^【待办-P[0-3](?:-#\d+)?\s*[:：]\s*", "", body)
                body = re.sub(r"】$", "", body)
                body = re.sub(r"[【】\r\n]+", " ", body).strip()
                if not body:
                    body = re.sub(r"[【】\r\n]+", " ", _TODO_MARKER_RE.sub("", orig_text)).strip()[:140]
                if not body:
                    continue
                if existing_anchors:
                    lvl, num = existing_anchors[0]
                    tag = f"【待办-P{lvl}-#{num}：{body[:160]}】" if num else f"【待办-P{lvl}：{body[:160]}】"
                else:
                    lvl = "1" if act.get("todo_level") == 1 else "2"
                    tag = f"【待办-P{lvl}：{body[:160]}】"
                if not _TODO_MARKER_RE.fullmatch(tag):
                    continue
                replacements[idx] = {**block, "text": tag}
                chapter_events.append({
                    "id": cid, "action": "wrap_todo", "reason": reason,
                    "before": orig_text[:180], "after": tag[:180],
                })
            elif kind == "strip_clause":
                cleaned = str(act.get("cleaned_text") or "").strip()
                if not _is_ordered_deletion_only(orig_text, cleaned):
                    continue
                # Preserve all cross-references and TODO anchors
                if any(ref not in cleaned for ref in existing_refs):
                    continue
                if any(
                    (f"【待办-P{lvl}-#{num}" if num else f"【待办-P{lvl}") not in cleaned
                    for lvl, num in existing_anchors
                ):
                    continue
                replacements[idx] = {**block, "text": cleaned}
                chapter_events.append({
                    "id": cid, "action": "strip_clause", "reason": reason,
                    "before": orig_text[:180], "after": cleaned[:180],
                })

        # Safety invariant: never leave a chapter with zero non-heading content if it originally had some
        remaining_after = [
            replacements.get(i, b) for i, b in enumerate(blocks) if i not in planned_drops
        ]
        had_body = any(isinstance(b, dict) and b.get("type") not in {"heading", "title"} for b in blocks)
        has_body = any(isinstance(b, dict) and b.get("type") not in {"heading", "title"} for b in remaining_after)
        if not remaining_after or (had_body and not has_body):
            # Cancel drops for this chapter, keep only safe replacements
            planned_drops.clear()
            chapter_events = [ev for ev in chapter_events if ev["action"] != "drop"]
            remaining_after = [replacements.get(i, b) for i, b in enumerate(blocks)]

        new_bid.append((key, remaining_after))
        applied.extend(chapter_events)

    return {**docs, "bid": new_bid}, applied


def _call_deepseek_clean_room(candidates: list[dict[str, Any]], secret: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from company_bid import provider
    from company_bid.deepseek_pricing import deepseek_cost_cny

    payload = {
        "paragraphs": [
            {
                "id": item["id"],
                "prev_heading": item["prev_heading"],
                "next_type": item["next_type"],
                "text": item["text"],
            }
            for item in candidates
        ]
    }
    if provider.redact_secret(payload, secret) != payload:
        raise ValueError("secret_in_payload")
    config = provider.ChatConfig(
        provider.DEEPSEEK_DIRECT_ENDPOINT,
        provider.DEEPSEEK_DIRECT_MODEL,
        max_attempts=1,
        timeout_seconds=45,
        max_input_chars=60000,
        max_output_tokens=2400,
        thinking_mode="disabled",
        reasoning_effort=None,
    )
    system = (
        _SYSTEM_INSTRUCTIONS
        + "\n严格按此 JSON Schema 输出单个 JSON 对象：\n"
        + json.dumps(CleanRoomResponse.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
    )
    request = provider.build_json_request(config, payload, system)
    started = datetime.now(timezone.utc)
    raw = provider.http_request(config.endpoint, request, secret, config.timeout_seconds)
    if len(raw) > 2 * 1024 * 1024 or secret.encode("utf-8") in raw:
        raise ValueError("invalid_response")
    data = json.loads(raw.decode("utf-8"))
    choice = (data.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("empty_content")
    parsed = CleanRoomResponse.model_validate_json(content, strict=False)
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    cny = deepseek_cost_cny(usage, at=started, model=config.model) if usage else None
    meta = {
        "model": config.model,
        "usage": usage,
        "cost_cny": str(cny["actual_cost_cny"]) if cny else None,
        "elapsed_seconds": round((datetime.now(timezone.utc) - started).total_seconds(), 3),
    }
    return [a.model_dump() for a in parsed.actions], meta


def clean_bid_docs(
    docs: dict[str, list[tuple[str, list[dict[str, Any]]]]],
    *,
    root: Path | None = None,
    enabled: bool | None = None,
    llm_caller=None,
) -> tuple[dict[str, list[tuple[str, list[dict[str, Any]]]]], dict[str, Any]]:
    """Run cached 1-shot evaluator-perspective prose cleanup on `bid` self-authored `p` blocks."""
    if enabled is False or os.environ.get(_ENABLE_ENV, "1").strip() == "0":
        return docs, {"status": "disabled", "candidate_count": 0, "applied_count": 0, "changes": []}

    candidates = extract_candidates(docs)
    if not candidates:
        return docs, {"status": "no_candidates", "candidate_count": 0, "applied_count": 0, "changes": []}

    secret = os.environ.get(_KEY_ENV, "").strip()
    if llm_caller is None and not secret:
        return docs, {"status": "skipped_no_credential", "candidate_count": len(candidates), "applied_count": 0, "changes": []}

    cache_key = sha256(
        json.dumps({"v": _PROMPT_VERSION, "candidates": candidates}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    cache_file = (root / "clean-room-cache" / f"{cache_key}.json") if root is not None else None
    raw_actions: list[dict[str, Any]] | None = None
    call_meta: dict[str, Any] = {}
    cache_hit = False

    if cache_file is not None and cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("actions"), list):
                raw_actions = cached["actions"]
                call_meta = cached.get("meta") if isinstance(cached.get("meta"), dict) else {}
                cache_hit = True
        except Exception:
            raw_actions = None

    if raw_actions is None:
        try:
            if llm_caller is not None:
                raw_actions, call_meta = llm_caller(candidates)
            else:
                raw_actions, call_meta = _call_deepseek_clean_room(candidates, secret)
            if cache_file is not None:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(
                    json.dumps({"cache_key": cache_key, "actions": raw_actions, "meta": call_meta}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        except (Exception, ValidationError) as exc:
            summary = {
                "status": "error_fallback",
                "error": type(exc).__name__,
                "candidate_count": len(candidates),
                "applied_count": 0,
                "changes": [],
            }
            if root is not None:
                try:
                    (root / "clean-room-audit.private.json").write_text(
                        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                except Exception:
                    pass
            return docs, summary

    cleaned_docs, applied = apply_actions(docs, raw_actions)
    summary = {
        "status": "applied",
        "cache_hit": cache_hit,
        "candidate_count": len(candidates),
        "proposed_count": len(raw_actions),
        "applied_count": len(applied),
        "counts_by_action": {
            kind: sum(1 for item in applied if item["action"] == kind)
            for kind in sorted({item["action"] for item in applied})
        },
        "meta": call_meta,
        "changes": applied,
    }
    if root is not None:
        try:
            (root / "clean-room-audit.private.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass
    return cleaned_docs, summary
