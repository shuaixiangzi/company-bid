"""Evaluate archive retrieval on deterministic synthetic records, without any provider traffic."""

from __future__ import annotations

import argparse
from collections import Counter
import ctypes
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import platform
from statistics import mean, median
import struct
import sys
from time import perf_counter

from company_bid.embeddings import get_embedding_backend
from .package_index import PackageIndex


# Each request has four deliberately relevant contracts. Other records include
# general work in the same industries but lack the stated method or deliverable.
SEMANTIC_CASES = (
    ("埋地金属输送设施须开展牺牲阳极日常管护", "长输管线镁合金棒更换", "对地保护电位巡查与耗损镁棒拆装"),
    ("采购外加电流法保护系统直流电源及控制柜", "管线恒电位仪成套供货", "整流机箱供货、通电、输出检查"),
    ("评估轨道交通运营泄漏电对输气设施的影响", "地铁沿线管道直流杂散电流勘查", "电流干扰时序监测与评估报告"),
    ("不挖沟条件下查明输油干线外壁锈蚀程度", "埋地钢管 ECDA 外腐蚀直接评价", "路由电位测量、筛选开挖复核点"),
    ("对油气场区地上金属设施喷砂并重做漆膜", "站场储罐工艺管线外表面涂层修缮", "防腐层除锈、底漆面漆施工"),
    ("远程采集沿线保护参数并自动推送异常告警", "智能测试桩无线监测终端建设", "电位数据自动回传与后台越限通知"),
    ("对承压部件焊缝做无损内部缺陷检查", "压力容器焊接接头 UT 超声波探伤", "反射信号判伤及等级评定"),
    ("控制桥面下钢筋锈蚀延长混凝土使用寿命", "桥梁砼中钢筋牺牲阳极防护", "耐久性治理与钢筋腐蚀电化学保护"),
    ("沿线密集量测通断电参数并编制里程曲线", "CIPS 阴保有效性密间隔调查", "同步通断保护源，输出分里程管地电位剖面"),
    ("定位埋设管路防护外膜破口并评估严重度", "DCVG 防腐层破损漏点调查", "直流电位梯度定位和缺陷分级"),
    ("评估输电走廊诱导电压的触电风险并治理", "管道交流干扰评估与固态去耦改造", "电网感应危险测算与排流器施工"),
    ("将保护装置数据上传至站控平台统一监控", "恒电位仪 Modbus SCADA 联调", "串口规约接入集控与点表通信测试"),
    ("对阴极防护地床实施深井回路更新", "外加电流阳极井改造", "更换竖井馈电电极、接线及焦炭填包"),
    ("用成像手段发现管路环缝夹渣和未熔合", "工业 X 射线 RT 焊口底片检测", "射线负片评定接头缺陷"),
    ("对潮位涨落区立管采用包覆方式保护", "码头钢桩浪溅区矿脂缠带施工", "海工金属构件分层包扎、外护套安装"),
    ("筛查高温介质管线保温结构内的壁厚减损", "CUI 隔热覆盖层下腐蚀检查", "局部拆除绝缘层并对管壁超声测厚"),
)
DISTRACTORS = (
    ("阴极保护设施巡检", "整流器巡看、标牌和巡线台账整理"),
    ("恒电位仪仓储备件采购", "备品备件入库、库存盘点和交接"),
    ("杂散电流基础测量", "场区接地导通检测及测试记录"),
    ("管道外腐蚀巡线", "围栏、地标及沿线占压排查"),
    ("站场防腐保温日常维护", "护栏修补和标识恢复"),
    ("智能测试桩维护", "电池更换、面板检查、防护罩验收"),
    ("无损检测设备校准", "仪器计量、标块标定及培训"),
    ("道路养护与厂区零星维修", "排水整治、土建修补与安全标志更新"),
    ("通信机柜及工业物联网安装", "仪表盘、交换机安装及网络巡查"),
    ("焊接工艺验证", "试样制取、热处理及拉伸试验"),
    ("输变电工器具维护", "配电回路与接地线巡查、定期带电检测"),
    ("气体计量撬调试", "压力表检定、数据记录和设备交付"),
)
PERSON_STATES = (
    ("active", "available"), ("active", "assigned"), ("active", "restricted"), ("retired_rehire", "available"),
    ("resigned", "available"), ("unknown", "unknown"), ("active", "unknown"), ("retired_rehire", "assigned"),
)
PERFORMANCE_FILTER = {"min_year": 2024, "max_year": 2026, "min_amount_wan": 100,
                      "require_contract_stamp": True, "require_invoice": True}


def synthetic_archive():
    groups, evidence, reviews, expected_tiers = {}, {}, {}, {}
    semantic_truth = [set() for _ in SEMANTIC_CASES]

    def add(gid, category, title, description, roles, facts):
        group = groups[gid] = {"group_id": gid, "category": category, "title": title, "evidence_ids": []}
        hashes = []
        for pos, role in enumerate(roles, 1):
            eid = f"{gid}-p{pos}"
            digest = sha256(eid.encode()).hexdigest()
            group["evidence_ids"].append(eid)
            hashes.append(digest)
            evidence[eid] = {"evidence_id": eid, "group_id": gid, "title": title, "sha256": digest, "page_role": role,
                             "description": description if pos == 1 else "", "structured_facts": facts if pos == 1 else {}}
        return hashes

    owners = ("青浦", "清河", "榆江", "远宁", "西原", "山海", "星津", "安平")
    for pos in range(1_000):
        gid = f"library-group-perf-{pos:04d}"
        if pos < 4 * len(SEMANTIC_CASES):
            case = pos // 4
            _, work, scope = SEMANTIC_CASES[case]
            semantic_truth[case].add(gid)
        else:
            work, scope = DISTRACTORS[pos % len(DISTRACTORS)]
        state = pos % 10
        title = f"{owners[pos % len(owners)]}作业区{work}标段{pos:04d}"
        owner = f"{owners[pos % len(owners)]}能源综合运营第{pos:04d}分公司"
        fields = [f"业主/采购单位：{owner}", f"服务范围/专业：{scope}", f"补充说明：合同编号 HT2026-{pos:04d}"]
        if state != 1:
            fields.append(f"签订年份：{2020 if state == 5 else 2024 + pos % 3}")
        if state != 2:
            fields.append(f"合同金额（万元）：{20 if state == 6 else 150 + pos % 420}")
        roles = ["合同首页", "合同范围"]
        if state != 3:
            roles.append("合同签章页")
        if state != 4:
            roles.append("发票")
        hashes = add(gid, "performance_contract", title, " | ".join(fields), roles, {})
        if state == 4:
            reviews[gid] = {"source_sha256": hashes, "verification_status": "human_verified",
                            "verified_absent_roles": ["invoice"], "page_roles": {"has_contract_stamp": True}}
        expected_tiers[gid] = ("excluded" if state in {4, 5, 6} else
                               "needs_verification" if state in {1, 2, 3} else "confirmed")

    personnel_truth = {}
    surnames, given = "林周郑许陈冯卫江", "泽宁峻博思远文清靖明"
    for pos in range(80):
        gid = f"library-group-person-{pos:03d}"
        person = surnames[pos // 10] + given[pos % 10] + "川"
        employment, dispatch = PERSON_STATES[pos % len(PERSON_STATES)]
        cp = f"CP{pos % 4 + 1}"
        facts = {"employment_status": employment, "dispatch_status": dispatch}
        if dispatch in {"assigned", "restricted"}:
            facts.update(current_project=f"作业区在建任务{pos:03d}", available_after="2027-06-30")
        add(gid, "personnel_social_security", f"{person} · 人员证书",
            f"人员姓名：{person} | 岗位/专业角色：防腐项目负责人 | 证书名称：AMPP {cp} | 资质/职称等级：中级工程师",
            ["职称证书", "劳动合同"] + (["社保证明"] if pos % 3 == 0 else []), facts)
        personnel_truth[gid] = (person, cp, employment, dispatch)
    return groups, evidence, reviews, semantic_truth, expected_tiers, personnel_truth


def _metrics(index, cases):
    rows = []
    for query, expected, method in cases:
        found = [item["group_id"] for item in getattr(index, method)(query=query, limit=len(index.cards))["items"]]
        rows.append({"query": query, "expected": sorted(expected), "top10": found[:10],
                     "recall_at_5": len(set(found[:5]) & expected) / len(expected),
                     "recall_at_10": len(set(found[:10]) & expected) / len(expected),
                     "precision_at_1": int(bool(found) and found[0] in expected),
                     "precision_at_5": len(set(found[:5]) & expected) / 5,
                     "reciprocal_rank": next((1 / (rank + 1) for rank, gid in enumerate(found) if gid in expected), 0)})
    return {**{key: mean(row[key] for row in rows) for key in
               ("recall_at_5", "recall_at_10", "precision_at_1", "precision_at_5", "reciprocal_rank")}, "queries": rows}


def safety_results(index, expected_tiers, personnel_truth):
    results = index.search_performances(**PERFORMANCE_FILTER, limit=1_000)
    strict = index.search_performances(**PERFORMANCE_FILTER, filter_mode="strict", limit=1_000)
    got = {row["group_id"]: row["match_tier"] for row in results["items"]}
    counts = dict(Counter(expected_tiers.values()))
    correct = sum(got.get(gid, "excluded") == expected for gid, expected in expected_tiers.items())
    staff = index.search_personnel(limit=80)["items"]
    assigned = [row for row in staff if row["dispatch_status"] in {"assigned", "restricted"}]
    dispatch_rank = {"available": 0, "unknown": 1, "assigned": 2, "restricted": 2}
    dispatch_order = [dispatch_rank[row["dispatch_status"]] for row in staff]
    people_correct = {
        "resigned_default_leaks": sum(personnel_truth[row["group_id"]][2] == "resigned" for row in staff),
        "assigned_and_restricted": len(assigned),
        "with_dispatch_warning": sum(bool(row["dispatch_warning"]) and row["current_project"] in row["dispatch_warning"]
                                    and row["available_after"] in row["dispatch_warning"] for row in assigned),
        "available_before_assigned": dispatch_order == sorted(dispatch_order),
    }
    return {
        "three_state": {"correct": correct, "total": len(expected_tiers), "expected": counts,
                        "unknown_false_exclusions": sum(tier == "needs_verification" and gid not in got
                                                        for gid, tier in expected_tiers.items()),
                        "known_excluded": results["excluded_count"],
                        "human_missing_invoice_correct": sum(gid.endswith("4") and gid not in got for gid in expected_tiers),
                        "strict_total": strict["total"],
                        "strict_confirmed": sum(expected_tiers[row["group_id"]] == "confirmed" for row in strict["items"])},
        "personnel": people_correct,
    }


def _rss():
    if os.name != "nt":
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    from ctypes import wintypes

    class Memory(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ("peak", "resident", "quota_peak", "quota", "paged_peak", "paged", "page", "page_peak")
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    process = kernel.GetCurrentProcess
    process.restype = wintypes.HANDLE
    counters = kernel.K32GetProcessMemoryInfo
    counters.argtypes = (wintypes.HANDLE, ctypes.POINTER(Memory), wintypes.DWORD)
    values = Memory()
    values.cb = ctypes.sizeof(values)
    if not counters(process(), ctypes.byref(values), values.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return values.resident


def _deny_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
                 "socket.sendto", "socket.sendmsg"}:
        raise RuntimeError("Network egress is disabled in the offline retrieval evaluation.")


def _time_queries(index, cases):
    times = []
    for _ in range(5):
        for query, _, method in cases:
            start = perf_counter()
            getattr(index, method)(query=query, limit=10)
            times.append((perf_counter() - start) * 1_000)
    return {"samples": len(times), "p50": median(times), "p95": sorted(times)[math.ceil(len(times) * 0.95) - 1],
            "max": max(times)}


def _time_isolated_postgres(dsn, groups, evidence, reviews, index, backend, vectors):
    from psycopg.conninfo import conninfo_to_dict

    from company_bid.platform.archive_index import PostgresArchiveVectorStore, _embedding_inputs, sync_archive_embeddings
    from company_bid.platform.db import Database
    from company_bid.platform.library_m3 import Library

    config = conninfo_to_dict(dsn)
    if (config.get("dbname") != "company_bid_m2_test_hybrid"
            or config.get("host") != "127.0.0.1" or config.get("hostaddr", "127.0.0.1") != "127.0.0.1"):
        raise ValueError("The benchmark requires the dedicated loopback company_bid_m2_test_hybrid database.")
    db = Database(dsn)
    db.migrate()
    with db._transaction() as connection:
        Library._company(connection, write=True)
        store = PostgresArchiveVectorStore(connection)
        if connection.execute("SELECT 1 FROM company_archive_embeddings LIMIT 1").fetchone():
            raise ValueError("The dedicated benchmark embedding table must be empty.")
        baseline = _embedding_inputs(groups, evidence, index)
        store.upsert(backend.model_id, {
            gid: (fingerprint, backend.dimensions, struct.pack(f"<{backend.dimensions}f", *vectors[gid]))
            for gid, (fingerprint, _) in baseline.items()
        })
        gid = "library-group-perf-0000"
        changed = {**groups, gid: {**groups[gid], "title": groups[gid]["title"] + " 补充维护范围"}}
        start = perf_counter()
        result = sync_archive_embeddings(connection, changed, evidence, reviews, backend)
        result["ms"] = (perf_counter() - start) * 1_000
        if result["encoded"] != 1 or result["unchanged"] != len(vectors) - 1:
            raise AssertionError("The incremental update did not encode exactly one changed package.")
        connection.rollback()
    return result


def evaluate(isolated_dsn=None):
    sys.addaudithook(_deny_network)
    groups, evidence, reviews, truth, expected_tiers, personnel_truth = synthetic_archive()
    baseline = PackageIndex(groups, evidence, verified_cards=reviews)
    documents = baseline.embedding_documents()
    performance_ids = [row["group_id"] for row in baseline.performances]
    personnel_ids = list(personnel_truth)
    before = _rss()
    start = perf_counter()
    backend = get_embedding_backend()
    if backend is None:
        raise RuntimeError("The pinned local ONNX model is required for the retrieval evaluation.")
    query = backend.embed_query(SEMANTIC_CASES[0][0])
    load_ms = (perf_counter() - start) * 1_000
    loaded = _rss()
    if len(query) != 512 or not math.isclose(math.hypot(*query), 1.0, abs_tol=1e-5):
        raise AssertionError("The local ONNX query vector is invalid.")
    start = perf_counter()
    performances = backend.encode_documents([documents[gid] for gid in performance_ids])
    performance_ms = (perf_counter() - start) * 1_000
    personnel = backend.encode_documents([documents[gid] for gid in personnel_ids])
    vectors = dict(zip(performance_ids + personnel_ids, performances + personnel, strict=True))
    hybrid = PackageIndex(groups, evidence, verified_cards=reviews, vectors=vectors, embed_query=backend.embed_query)
    # Measure steady-state query latency after one warm query, without caching query vectors.
    hybrid.search_performances(query=SEMANTIC_CASES[0][0])
    start = perf_counter()
    backend.encode_documents([documents[performance_ids[0]] + " 合同范围更新"])
    update_ms = (perf_counter() - start) * 1_000
    cross = [(case[0], expected, "search_performances") for case, expected in zip(SEMANTIC_CASES, truth, strict=True)]
    target = baseline.performances[82]
    exact = [(target["owner"], {target["group_id"]}, "search_performances"),
             ("HT2026-0082", {target["group_id"]}, "search_performances"),
             (personnel_truth[personnel_ids[3]][0], {personnel_ids[3]}, "search_personnel")]
    exact.extend((cp, {gid for gid, row in personnel_truth.items() if row[1] == cp and row[2] != "resigned"}, "search_personnel")
                 for cp in ("CP2", "CP3"))
    report = {
        "environment": {"python": platform.python_version(), "platform": platform.platform(), "cpu_count": os.cpu_count(),
                        "python_socket_egress_blocked": True, "external_llm_calls": 0, "external_ocr_calls": 0},
        "corpus": {"performances": len(performance_ids), "personnel": len(personnel_ids), "synthetic": True},
        "embedder": {"model_id": backend.model_id, "dimensions": len(query), "sample_l2": math.hypot(*query),
                     "cold_load_and_first_query_ms": load_ms, "rss_delta_mb": (loaded - before) / 1_000_000,
                     "performance_encoding_ms": performance_ms, "single_document_encoding_ms": update_ms},
        "measurements": {name: {"cross_term": _metrics(index, cross), "exact": _metrics(index, exact),
                                "query_ms": _time_queries(index, cross), **safety_results(index, expected_tiers, personnel_truth)}
                         for name, index in (("bm25", baseline), ("hybrid_rrf", hybrid))},
    }
    if isolated_dsn:
        report["incremental_postgres"] = _time_isolated_postgres(isolated_dsn, groups, evidence, reviews, baseline, backend, vectors)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--isolated-dsn-file", type=Path)
    args = parser.parse_args()
    report = evaluate(args.isolated_dsn_file.read_text(encoding="utf-8-sig").strip() if args.isolated_dsn_file else None)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(args.report)


if __name__ == "__main__":
    main()
