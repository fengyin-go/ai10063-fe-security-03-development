"""联合发布验收端到端演练（只使用虚构文件名与无害说明）。

用法（在 backend/ 下）：
    RELEASE_ROOM_ROOT=runtime/release-room-e2e \
    .venv/bin/python -I tests/e2e_release_room.py

脚本会：
1. 以 frontend 默认构建产物为对照切出 desk/app 两类试建包，并构造一份含
   虚构文件名的测试映射和一份引用缺失资产的坏包；
2. 启动真实 uvicorn，经 HTTP 走完预检、双通道独立交付、审核席位、
   移席/冒签拦截、打包失败保版本、测试映射拦截替换、联合激活；
3. 直接请求 /live/desk/ 与 /live/app/ 验证两个页面与映射地址的真实状态码。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
WORKSPACE = BACKEND.parent
DIST = WORKSPACE / "frontend" / "dist"
ROOM_ROOT = Path(os.environ.get("RELEASE_ROOM_ROOT", BACKEND / "runtime" / "release-room-e2e"))
FIXTURES = ROOM_ROOT / "fixtures"
BASE = "http://127.0.0.1:8011"

failures: list[str] = []


def check(name: str, condition: bool, detail: object = "") -> None:
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" :: {detail}" if detail and not condition else ""))
    if not condition:
        failures.append(f"{name} :: {detail}")


def request(method: str, path: str, body: dict | None = None, expect: int | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            status = resp.status
    except urllib.error.HTTPError as error:
        payload = json.loads(error.read().decode("utf-8"))
        status = error.code
    if expect is not None:
        check(f"HTTP {method} {path} -> {expect}", status == expect, f"got {status} {payload}")
    return status, payload


def http_status(path: str) -> int:
    try:
        with urllib.request.urlopen(BASE + path, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as error:
        return error.code


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def wait_for_port(port: int, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise RuntimeError("uvicorn 未在规定时间内监听")


# ---------------------------------------------------------------- 试建包夹具
def build_fixtures() -> dict[str, Path]:
    if FIXTURES.exists():
        shutil.rmtree(FIXTURES)
    if not DIST.exists():
        raise SystemExit(f"缺少默认构建产物 {DIST}，请先在 frontend/ 执行 npm run build")

    desk_good = FIXTURES / "desk-good"
    shutil.copytree(DIST / "desk", desk_good)
    # 只含虚构文件名和无害说明的测试映射。
    write_json(
        desk_good / "test-mapping.json",
        {
            "purpose": "发布验收演练用测试映射，不包含任何真实文件",
            "fictional_files": [
                "fictional-demo-a.js",
                "fictional-demo-b.map",
                "assets/fictional-demo-c.css",
            ],
            "harmless_note": "文件名均为虚构，仅用于验证预检与拦截逻辑",
        },
    )

    app_good = FIXTURES / "app-good"
    app_good.mkdir(parents=True)
    shutil.copy2(DIST / "index.html", app_good / "index.html")
    shutil.copytree(DIST / "assets", app_good / "assets")

    app_good2 = FIXTURES / "app-good-r2"
    shutil.copytree(app_good, app_good2)
    index = app_good2 / "index.html"
    index.write_text(
        index.read_text(encoding="utf-8") + "\n<!-- release-room e2e r2 marker -->\n",
        encoding="utf-8",
    )

    # 坏包：入口引用了交付集中不存在的哈希资产，复现“映射地址 404”。
    broken = FIXTURES / "app-broken"
    broken.mkdir(parents=True)
    (broken / "index.html").write_text(
        '<!doctype html><script type="module" src="/assets/index-MISSING-HASH.js"></script>'
        '<link rel="stylesheet" href="/assets/fictional-missing.css">',
        encoding="utf-8",
    )

    desk_without_mapping = FIXTURES / "desk-clean"
    shutil.copytree(DIST / "desk", desk_without_mapping)

    # 私有排障附件：其中一份与待公开静态文件同名。
    attach_dir = FIXTURES / "private-attachments"
    attach_dir.mkdir(parents=True)
    (attach_dir / "troubleshoot-internal.txt").write_text(
        "内部排障记录（无害虚构内容），不随静态目录公开。\n", encoding="utf-8"
    )
    hashed_asset = next((app_good / "assets").glob("*.js")).name
    (attach_dir / hashed_asset).write_text(
        "// 同名内部附件：与公开资产同名但内容不同，必须隔离，不能覆盖公开文件\n",
        encoding="utf-8",
    )
    return {
        "desk_good": desk_good,
        "app_good": app_good,
        "app_good2": app_good2,
        "app_broken": broken,
        "desk_clean": desk_without_mapping,
        "attach_dir": attach_dir,
        "hashed_asset": hashed_asset,
    }


def main() -> int:
    fx = build_fixtures()
    hashed_asset = fx["hashed_asset"]

    env = dict(os.environ)
    env["RELEASE_ROOM_ROOT"] = str(ROOM_ROOT)
    env["WORKBENCH_DB"] = str(BACKEND / "runtime" / "e2e-workbench.sqlite3")
    server = subprocess.Popen(
        [
            str(BACKEND / ".venv" / "bin" / "uvicorn"),
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8011",
        ],
        cwd=BACKEND,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        wait_for_port(8011)
        run_scenarios(fx, hashed_asset)
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()

    print("\n==== 总结 ====")
    if failures:
        print(f"{len(failures)} 项未通过：")
        for item in failures:
            print(" -", item)
        return 1
    print("全部联合发布验收场景通过。")
    return 0


def run_scenarios(fx: dict, hashed_asset: str) -> None:
    # ------------------------------------------------ P0 预检：坏包 404 / 默认构建对照
    status, report = request(
        "POST",
        "/api/release-room/preflight?package_dir=" + urllib.parse.quote(str(fx["app_broken"])),
        expect=200,
    )
    codes = {issue["code"] for issue in report["issues"]}
    check("坏包预检判定不合格", report["ok"] is False)
    check("预检指出具体 404 映射文件", "MAPPING_404" in codes, report["issues"])
    missing = [i["path"] for i in report["issues"] if i["code"] == "MAPPING_404"]
    check(
        "404 清单点名缺失的哈希脚本与样式",
        "assets/index-MISSING-HASH.js" in missing and "assets/fictional-missing.css" in missing,
        missing,
    )

    status, control = request(
        "POST",
        "/api/release-room/preflight?package_dir=" + urllib.parse.quote(str(DIST)),
        expect=200,
    )
    check("默认构建（对照）预检合格", control["ok"] is True, control["issues"])
    control_paths = {item["path"] for item in control["manifest"]}
    check(
        "对照包同时覆盖反馈台静态文件与业务入口资产",
        {"desk/index.html", "desk/main.js", "index.html", f"assets/{hashed_asset}"} <= control_paths,
        sorted(control_paths),
    )

    # ------------------------------------------------ P1 首次联合发布（含测试映射）
    status, rel1 = request(
        "POST",
        "/api/release-room/releases",
        {"release": "REL-E2E-01", "note": "首次联合发布", "reviewers": {"app": "甲", "desk": "丁"}},
        expect=200,
    )
    request(
        "POST",
        "/api/release-room/releases/REL-E2E-01/channels/app/seat/eligible",
        {"reviewer": "乙"},
        expect=200,
    )

    status, desk_r1 = request(
        "POST",
        "/api/release-room/releases/REL-E2E-01/channels/desk/submissions",
        {"submitter": "反馈台交付人", "package_dir": str(fx["desk_good"]), "note": "反馈台首版含测试映射"},
        expect=200,
    )
    status, app_r1 = request(
        "POST",
        "/api/release-room/releases/REL-E2E-01/channels/app/submissions",
        {"submitter": "业务入口交付人", "package_dir": str(fx["app_good"]), "note": "业务入口首版"},
        expect=200,
    )
    check("反馈台修订待审核", desk_r1["status"] == "待审核")
    check("业务入口修订待审核", app_r1["status"] == "待审核")
    check("预检识别测试映射文件", desk_r1["test_mapping_paths"] == ["test-mapping.json"])
    public_paths = {item["path"] for item in desk_r1["public_files"]}
    check(
        "预检列出将被公开的具体静态文件",
        {"index.html", "main.js", "client.js", "desk.css", "test-mapping.json"} == public_paths,
        sorted(public_paths),
    )
    check(
        "公开清单附带可核对的线上 URL",
        all(item["public_url"].startswith("/live/desk/") for item in desk_r1["public_files"]),
    )

    request(
        "POST",
        "/api/release-room/releases/REL-E2E-01/channels/app/approvals",
        {"rev": 1, "approver": "甲"},
        expect=200,
    )
    request(
        "POST",
        "/api/release-room/releases/REL-E2E-01/channels/desk/approvals",
        {"rev": 1, "approver": "丁"},
        expect=200,
    )
    # 单方批准时联合激活必须被拒绝（下方两边批准后才允许激活）。
    status, joint1 = request(
        "POST", "/api/release-room/releases/REL-E2E-01/activate", {"operator": "值班人"}, expect=200
    )
    check("首个联合版本号为 1", joint1["joint_version"] == 1)

    check("反馈台页面线上 200", http_status("/live/desk/") == 200)
    check("反馈台脚本映射 200", http_status("/live/desk/main.js") == 200)
    check("业务入口页面线上 200", http_status("/live/app/") == 200)
    check("业务入口哈希脚本映射 200", http_status(f"/live/app/assets/{hashed_asset}") == 200)
    check("坏包点名的缺失映射在线上确实 404", http_status("/live/app/assets/index-MISSING-HASH.js") == 404)
    check("首版测试映射随试建包可访问", http_status("/live/desk/test-mapping.json") == 200)

    # ------------------------------------------------ P2 打包失败：线上完整保留上一成功版
    status, failed = request(
        "POST",
        "/api/release-room/releases/REL-E2E-01/channels/app/submissions",
        {"submitter": "业务入口交付人", "simulate_pack_failure": True, "note": "模拟附件打包失败"},
        expect=200,
    )
    check("打包失败修订被标记", failed["status"] == "打包失败" and failed["pack_failed"] is True)
    status, view = request("GET", "/api/release-room/releases/REL-E2E-01", expect=200)
    check("打包失败不改变活动修订指针", view["channels"]["app"]["active_rev"] == 1)
    check("线上仍指向联合版 1", view["live"]["joint_version"] == 1)
    check("打包失败后页面仍 200", http_status("/live/app/") == 200)
    check("打包失败后哈希脚本仍 200", http_status(f"/live/app/assets/{hashed_asset}") == 200)

    # 坏包可提交待审，但预检不合格即不能批准、不能联合激活。
    status, broken_rev = request(
        "POST",
        "/api/release-room/releases/REL-E2E-01/channels/app/submissions",
        {"submitter": "业务入口交付人", "package_dir": str(fx["app_broken"])},
        expect=200,
    )
    check("坏包修订预检不合格", broken_rev["preflight"]["ok"] is False)
    status, err = request(
        "POST",
        "/api/release-room/releases/REL-E2E-01/channels/app/approvals",
        {"rev": broken_rev["rev"], "approver": "甲"},
        expect=409,
    )
    check("预检不合格禁止批准", err["detail"]["code"] == "PREFLIGHT_FAILED", err)

    # ------------------------------------------------ P3 独立重传：只替换本方，另一方清单不被覆盖
    request(
        "POST",
        "/api/release-room/releases",
        {"release": "REL-E2E-02", "note": "独立重传演练", "reviewers": {"app": "甲", "desk": "丁"}},
        expect=200,
    )
    request(
        "POST",
        "/api/release-room/releases/REL-E2E-02/channels/desk/submissions",
        {"submitter": "反馈台交付人", "package_dir": str(fx["desk_clean"])},
        expect=200,
    )
    request(
        "POST",
        "/api/release-room/releases/REL-E2E-02/channels/app/submissions",
        {"submitter": "业务入口交付人", "package_dir": str(fx["app_good"])},
        expect=200,
    )
    request(
        "POST",
        "/api/release-room/releases/REL-E2E-02/channels/desk/approvals",
        {"rev": 1, "approver": "丁"},
        expect=200,
    )
    request(
        "POST",
        "/api/release-room/releases/REL-E2E-02/channels/app/approvals",
        {"rev": 1, "approver": "甲"},
        expect=200,
    )
    request("POST", "/api/release-room/releases/REL-E2E-02/activate", {"operator": "值班人"}, expect=200)

    status, app_r2 = request(
        "POST",
        "/api/release-room/releases/REL-E2E-02/channels/app/submissions",
        {
            "submitter": "业务入口交付人",
            "package_dir": str(fx["app_good2"]),
            "internal_attachments": [
                str(fx["attach_dir"] / "troubleshoot-internal.txt"),
                str(fx["attach_dir"] / hashed_asset),
            ],
            "note": "甲方补传，附需隔离的私有附件",
        },
        expect=200,
    )
    check("补传生成新待审修订", app_r2["status"] == "待审核" and app_r2["rev"] == 2)
    status, view2 = request("GET", "/api/release-room/releases/REL-E2E-02", expect=200)
    desk_state = view2["channels"]["desk"]
    check("另一方已批准清单未被覆盖", desk_state["active_rev"] == 1)
    check("另一方修订仍为已批准", desk_state["revisions"][0]["status"] == "已批准")
    quarantined = {q["name"]: q for q in app_r2["quarantined_attachments"]}
    check("私有附件被隔离不公开", set(quarantined) == {"troubleshoot-internal.txt", hashed_asset})
    check(
        "同名内部附件标记与公开文件撞名",
        quarantined[hashed_asset]["same_name_public_file"] == hashed_asset,
    )
    public_names = {Path(item["path"]).name for item in app_r2["public_files"]}
    check("隔离附件不进入公开清单", "troubleshoot-internal.txt" not in public_names)
    check("同名公开资产仍保留原文件", hashed_asset in public_names)

    # 两份清单未同时合格前不能联合激活。
    status, err = request(
        "POST", "/api/release-room/releases/REL-E2E-02/activate", {"operator": "值班人"}, expect=409
    )
    check("待审未批准时拒绝联合激活", err["detail"]["code"] == "JOINT_NOT_READY", err)

    # ------------------------------------------------ P4 并发提交 + 测试映射拦截替换
    import threading

    barrier = threading.Barrier(2)
    results: dict[str, dict] = {}

    def concurrent_submit(channel: str, package: Path) -> None:
        barrier.wait()
        _, payload = request(
            "POST",
            f"/api/release-room/releases/REL-E2E-02/channels/{channel}/submissions",
            {"submitter": f"{channel}并发交付人", "package_dir": str(package)},
        )
        results[channel] = payload

    t1 = threading.Thread(target=concurrent_submit, args=("desk", fx["desk_good"]))
    t2 = threading.Thread(target=concurrent_submit, args=("app", fx["app_good"]))
    t1.start(); t2.start(); t1.join(); t2.join()
    check("并发交付两边均落待审修订", all(r["status"] == "待审核" for r in results.values()), results)

    status, view2 = request("GET", "/api/release-room/releases/REL-E2E-02", expect=200)
    check("并发后反馈台活动版为 r2", view2["channels"]["desk"]["active_rev"] == 2)
    check("并发后业务入口活动版为 r3", view2["channels"]["app"]["active_rev"] == 3)
    request(
        "POST",
        "/api/release-room/releases/REL-E2E-02/channels/desk/approvals",
        {"rev": 2, "approver": "丁"},
        expect=200,
    )
    request(
        "POST",
        "/api/release-room/releases/REL-E2E-02/channels/app/approvals",
        {"rev": 3, "approver": "甲"},
        expect=200,
    )
    status, err = request(
        "POST", "/api/release-room/releases/REL-E2E-02/activate", {"operator": "值班人"}, expect=409
    )
    check(
        "最后传入附件含测试映射时拒绝替换",
        err["detail"]["code"] == "TEST_MAPPING_BLOCKS_REPLACEMENT",
        err,
    )
    status, view2 = request("GET", "/api/release-room/releases/REL-E2E-02", expect=200)
    check("两个页面保持上次获准联合版本", view2["live"]["joint_version"] == 2)
    check("反馈台仍服务上一获准版本", http_status("/live/desk/") == 200)
    check("业务入口仍服务上一获准版本", http_status("/live/app/") == 200)
    check("上一获准版本不含测试映射路径", http_status("/live/desk/test-mapping.json") == 404)

    # 值班人核对联合生效的两份清单。
    status, live = request(
        "GET", "/api/release-room/releases/REL-E2E-02/live-manifest", expect=200
    )
    check("联合清单含两个入口", set(live["channels"]) == {"desk", "app"})
    check(
        "联合清单保留提交人与批准人追溯",
        live["channels"]["app"]["approver"] == "甲"
        and live["channels"]["desk"]["approver"] == "丁",
        live["live"]["people"],
    )
    check("联合清单逐文件可核对", len(live["channels"]["desk"]["public_files"]) >= 4)

    # ------------------------------------------------ P5A 甲保留原审核席位
    seat_scenario(
        "REL-E2E-03A",
        fx,
        hashed_asset,
        transfer=False,
        expect_final_approver="甲",
    )
    # ------------------------------------------------ P5B 未生效复核完整移席给乙
    seat_scenario(
        "REL-E2E-03B",
        fx,
        hashed_asset,
        transfer=True,
        expect_final_approver="乙",
    )


def seat_scenario(release: str, fx: dict, hashed_asset: str, *, transfer: bool,
                  expect_final_approver: str) -> None:
    label = "移席乙" if transfer else "甲保留席位"
    request(
        "POST",
        "/api/release-room/releases",
        {"release": release, "note": label, "reviewers": {"app": "甲", "desk": "丁"}},
        expect=200,
    )
    request(
        "POST",
        f"/api/release-room/releases/{release}/channels/app/seat/eligible",
        {"reviewer": "乙"},
        expect=200,
    )
    request(
        "POST",
        f"/api/release-room/releases/{release}/channels/app/submissions",
        {"submitter": "业务入口交付人", "package_dir": str(fx["app_good"])},
        expect=200,
    )
    request(
        "POST",
        f"/api/release-room/releases/{release}/channels/desk/submissions",
        {"submitter": "反馈台交付人", "package_dir": str(fx["desk_clean"])},
        expect=200,
    )
    # 补传前：甲先到并批准静态入口首版。
    request(
        "POST",
        f"/api/release-room/releases/{release}/channels/app/approvals",
        {"rev": 1, "approver": "甲"},
        expect=200,
    )
    # 甲侧补传：仅变更甲侧并带需隔离的私有附件，旧批准修订被取代。
    status, r2 = request(
        "POST",
        f"/api/release-room/releases/{release}/channels/app/submissions",
        {
            "submitter": "业务入口交付人",
            "package_dir": str(fx["app_good2"]),
            "internal_attachments": [str(fx["attach_dir"] / "troubleshoot-internal.txt")],
        },
        expect=200,
    )
    status, seat = request(
        "GET", f"/api/release-room/releases/{release}/channels/app/seat", expect=200
    )
    # 操作前即可见：谁可重新批准、是否可移交。
    check(f"[{label}] 操作前可见当前可批准人", seat["who_may_approve"] == ["甲"], seat)
    check(f"[{label}] 乙具备接手资格且可见", "乙" in seat["eligible_reviewers"])
    check(f"[{label}] 席位可移交状态可见", seat["may_transfer"] is True)
    check(
        f"[{label}] 甲核对的是剔除附件后的新公开清单",
        "troubleshoot-internal.txt"
        not in {Path(i["path"]).name for i in r2["public_files"]},
    )

    if transfer:
        # 非席位持有人无权移交。
        status, err = request(
            "POST",
            f"/api/release-room/releases/{release}/channels/app/seat/transfer",
            {"from_name": "乙", "to_name": "乙"},
            expect=403,
        )
        check(f"[{label}] 乙不能自行夺席", err["detail"]["code"] == "SEAT_HOLDER_MISMATCH", err)
        status, seat_after = request(
            "POST",
            f"/api/release-room/releases/{release}/channels/app/seat/transfer",
            {"from_name": "甲", "to_name": "乙"},
            expect=200,
        )
        check(f"[{label}] 移交后席位持有人为乙", seat_after["holder"] == "乙")
        check(f"[{label}] 移交后甲不再具备批准权", seat_after["who_may_approve"] == ["乙"])
        # 甲尝试在新修订上批准 = 冒签，必须被拦截并留痕。
        status, err = request(
            "POST",
            f"/api/release-room/releases/{release}/channels/app/approvals",
            {"rev": 2, "approver": "甲"},
            expect=403,
        )
        check(f"[{label}] 移席后甲不能冒签新修订", err["detail"]["code"] == "APPROVER_FORBIDDEN", err)
        status, audit = request(
            "GET",
            "/api/release-room/audit?release="
            + urllib.parse.quote(release)
            + "&actor="
            + urllib.parse.quote("甲"),
            expect=200,
        )
        events = {item["event"] for item in audit["items"]}
        check(f"[{label}] 冒签尝试进入审计留痕", "approval.denied_attempt" in events, events)
        # 甲仍可查证自己在旧签上的记录。
        status, view = request("GET", f"/api/release-room/releases/{release}", expect=200)
        old_approval = view["channels"]["app"]["revisions"][0]["approval"]
        check(f"[{label}] 甲的旧签仍可查证", old_approval and old_approval["approver"] == "甲")
        request(
            "POST",
            f"/api/release-room/releases/{release}/channels/app/approvals",
            {"rev": 2, "approver": "乙"},
            expect=200,
        )
    else:
        request(
            "POST",
            f"/api/release-room/releases/{release}/channels/app/approvals",
            {"rev": 2, "approver": "甲"},
            expect=200,
        )

    request(
        "POST",
        f"/api/release-room/releases/{release}/channels/desk/approvals",
        {"rev": 1, "approver": "丁"},
        expect=200,
    )
    status, joint = request(
        "POST", f"/api/release-room/releases/{release}/activate", {"operator": "值班人"}, expect=200
    )
    check(
        f"[{label}] 最终发布记录批准人正确",
        joint["channels"]["app"]["approver"] == expect_final_approver,
        joint["channels"]["app"]["approver"],
    )
    check(
        f"[{label}] 提交人始终可追溯且未被冒签替换",
        joint["channels"]["app"]["submitter"] == "业务入口交付人",
    )
    check(
        f"[{label}] 另一入口提交人与批准保持可追溯",
        joint["channels"]["desk"]["submitter"] == "反馈台交付人"
        and joint["channels"]["desk"]["approver"] == "丁",
    )
    check(f"[{label}] 联合激活后反馈台可打开", http_status("/live/desk/") == 200)
    check(f"[{label}] 联合激活后合同模块可打开", http_status("/live/app/") == 200)


if __name__ == "__main__":
    sys.exit(main())
