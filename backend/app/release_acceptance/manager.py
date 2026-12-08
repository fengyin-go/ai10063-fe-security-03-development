"""发布验收（release room）：反馈台静态目录与业务入口打包资产的联合交付管控。

两类前端交付件走不同的构建路径：

* ``desk`` 反馈台：脚本直接放在 ``frontend/public/desk`` 静态目录，构建时原样拷贝；
* ``app`` 业务入口：Vue/Vite 打包，入口 ``index.html`` 引用带哈希的 ``assets/``。

本模块把两个入口的每次交付登记为同一发布号下相互独立的修订（revision），
分别做发布预检、审核席位管理，并在两边同一版修订均审核通过时原子联合激活；
线上文件集通过符号链接切换，任何打包失败或含测试映射的替换尝试都不得影响
上一成功版本。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 两个独立交付入口。标签面向发布人员，key 面向接口。
CHANNELS = ("desk", "app")
CHANNEL_LABELS = {"desk": "反馈台静态目录", "app": "业务入口打包资产"}

# 测试映射文件名标记：只允许出现在试建包里，内容仅含虚构文件名与无害说明。
TEST_MAPPING_MARKERS = ("test-mapping", "test_mapping", "测试映射")

# 入口页面里需要落地存在的本地引用：src/href、JS import、CSS url()。
_REF_RE = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+)["']""")
_JS_IMPORT_RE = re.compile(r"""(?:from|import)\s*\(\s*["']([^"']+)["']|from\s*["']([^"']+)["']""")
_CSS_URL_RE = re.compile(r"""url\(\s*["']?([^"')]+)["']?\s*\)""")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_test_mapping(rel_path: str) -> bool:
    name = Path(rel_path).name.lower()
    return any(marker in name for marker in TEST_MAPPING_MARKERS)


def _local_refs(value: str) -> list[str]:
    refs = [m.group(1) for m in _REF_RE.finditer(value)]
    refs += [a or b for a, b in (m.groups() for m in _JS_IMPORT_RE.finditer(value))]
    refs += [m.group(1) for m in _CSS_URL_RE.finditer(value)]
    return [
        ref.strip()
        for ref in refs
        if ref
        and not ref.startswith(("http://", "https://", "//", "#", "data:"))
        # 仅校验指向静态文件的引用；"/contract" 这类无扩展名的是 SPA 路由，不是文件映射。
        and Path(ref.split("?", 1)[0].split("#", 1)[0]).suffix
    ]


class ReleaseRoomError(Exception):
    """业务规则拒绝；router 统一转成带 code 的 4xx。"""

    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class ReleaseRoom:
    """文件系统持久化的联合发布状态机，进程内加锁串行化写操作。"""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.pkg_root = self.root / "packages"
        self.quarantine_root = self.root / "quarantine"
        self.version_root = self.root / "versions"
        self.live_root = self.root / "live"
        self.state_path = self.root / "state.json"
        self.audit_path = self.root / "audit.log.jsonl"
        for directory in (
            self.root,
            self.pkg_root,
            self.quarantine_root,
            self.version_root,
            self.live_root,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._state = self._load_state()

    # ------------------------------------------------------------------ 持久化
    def _load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {"joint_seq": 0, "releases": {}}

    def _save_state(self) -> None:
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, self.state_path)

    def _audit(self, event: str, **details: Any) -> dict[str, Any]:
        record = {
            "seq": sum(1 for _ in self.audit_path.open(encoding="utf-8"))
            if self.audit_path.exists()
            else 0,
            "at": now_iso(),
            "event": event,
            **details,
        }
        with self.audit_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def audit_tail(
        self,
        release: str | None = None,
        channel: str | None = None,
        actor: str | None = None,
    ) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        records = []
        for line in self.audit_path.read_text(encoding="utf-8").splitlines():
            item = json.loads(line)
            if release and item.get("release") != release:
                continue
            if channel and item.get("channel") != channel:
                continue
            if actor and item.get("actor") != actor:
                continue
            records.append(item)
        return records

    # ------------------------------------------------------------- 发布号/通道
    def _require_channel(self, channel: str) -> str:
        if channel not in CHANNELS:
            raise ReleaseRoomError(
                "UNKNOWN_CHANNEL",
                f"未知交付入口：{channel}，仅支持 {'、'.join(CHANNELS)}",
                status=404,
            )
        return channel

    def _require_release(self, release: str) -> dict[str, Any]:
        record = self._state["releases"].get(release)
        if record is None:
            raise ReleaseRoomError(
                "UNKNOWN_RELEASE", f"发布号 {release} 不存在", status=404
            )
        return record

    def open_release(
        self, release: str | None, note: str, reviewers: dict[str, str] | None
    ) -> dict[str, Any]:
        with self.lock:
            if release is None:
                day = datetime.now().strftime("%Y%m%d")
                seq = len(self._state["releases"]) + 1
                release = f"REL-{day}-{seq:02d}"
            if release in self._state["releases"]:
                raise ReleaseRoomError("RELEASE_EXISTS", f"发布号 {release} 已开启")
            reviewers = reviewers or {}
            record = {
                "release": release,
                "opened_at": now_iso(),
                "note": note,
                "channels": {
                    ch: {
                        "label": CHANNEL_LABELS[ch],
                        "submitter": None,
                        "active_rev": None,
                        "revisions": [],
                        "seat": {
                            "holder": reviewers.get(ch),
                            "eligible_reviewers": [],
                            "transferred": False,
                            "history": [],
                        },
                    }
                    for ch in CHANNELS
                },
                "live": None,
            }
            self._state["releases"][release] = record
            self._save_state()
            self._audit("release.opened", release=release, actor="system", details={"note": note})
            return self.public_release(record)

    def list_releases(self) -> list[dict[str, Any]]:
        with self.lock:
            return [self.public_release(r) for r in self._state["releases"].values()]

    # ------------------------------------------------------------------ 预检
    def preflight(self, package_dir: Path) -> dict[str, Any]:
        """对一份试建包做联合验收预检，不修改任何发布状态。"""
        package_dir = Path(package_dir)
        if not package_dir.is_dir():
            raise ReleaseRoomError(
                "PACKAGE_NOT_FOUND", f"试建包目录不存在：{package_dir}", status=400
            )
        files = sorted(p for p in package_dir.rglob("*") if p.is_file())
        manifest: list[dict[str, Any]] = []
        rel_set: set[str] = set()
        for path in files:
            rel = path.relative_to(package_dir).as_posix()
            rel_set.add(rel)
            manifest.append(
                {"path": rel, "size": path.stat().st_size, "sha256": sha256_of(path)}
            )

        issues: list[dict[str, str]] = []
        entry = next((m for m in manifest if m["path"] == "index.html"), None)
        entry_present = entry is not None
        if not entry_present:
            issues.append(
                {
                    "code": "ENTRY_MISSING",
                    "path": "index.html",
                    "message": "缺少入口 index.html，页面无法打开",
                }
            )

        referenced: set[str] = set()
        for item in manifest:
            if not item["path"].endswith((".html", ".js", ".css")):
                continue
            text = (package_dir / item["path"]).read_text(encoding="utf-8", errors="ignore")
            base = Path(item["path"]).parent
            for ref in _local_refs(text):
                target = (base / ref.lstrip("/")).as_posix()
                referenced.add(target)
                if target not in rel_set:
                    # 这正是“主入口脚本映射地址 404”的离线复现：
                    # 入口引用了资产路径，但打包产物里没有这份文件。
                    issues.append(
                        {
                            "code": "MAPPING_404",
                            "path": target,
                            "referenced_from": item["path"],
                            "message": (
                                f"{item['path']} 引用的 {target} 在交付文件中缺失，"
                                "上线后该映射地址返回 404"
                            ),
                        }
                    )

        test_mappings = [
            {
                "path": item["path"],
                "fictional_only": True,
                "note": "测试映射，仅含虚构文件名与无害说明；含此文件的修订不得替换已上线版本",
            }
            for item in manifest
            if is_test_mapping(item["path"])
        ]
        checks = {
            "entry_point_present": entry_present,
            "referenced_files_present": not any(
                issue["code"] == "MAPPING_404" for issue in issues
            ),
            "manifest_integrity": True,
        }
        return {
            "ok": not issues,
            "package_root": str(package_dir),
            "checks": checks,
            "issues": issues,
            "manifest": manifest,
            "test_mappings": test_mappings,
            "stats": {
                "file_count": len(manifest),
                "total_size": sum(item["size"] for item in manifest),
            },
        }

    # ------------------------------------------------------------- 交付/重传
    def submit(
        self,
        release: str,
        channel: str,
        submitter: str,
        package_dir: Path | None,
        internal_attachments: list[Path] | None = None,
        simulate_pack_failure: bool = False,
        note: str = "",
    ) -> dict[str, Any]:
        with self.lock:
            record = self._require_release(release)
            self._require_channel(channel)
            channel_state = record["channels"][channel]
            rev_no = len(channel_state["revisions"]) + 1
            rev_dir = self.pkg_root / release / channel / f"r{rev_no}"

            # 模拟附件打包失败：不落任何待审文件，不动线上版本，只留失败记录。
            if simulate_pack_failure:
                failed = {
                    "rev": rev_no,
                    "channel": channel,
                    "submitter": submitter,
                    "created_at": now_iso(),
                    "status": "打包失败",
                    "pack_failed": True,
                    "note": note or "模拟附件打包失败",
                    "approval": None,
                    "public_file_count": 0,
                    "test_mapping_paths": [],
                    "quarantined_attachments": [],
                    "package_dir": None,
                    "preflight": {
                        "ok": False,
                        "issues": [
                            {
                                "code": "PACK_FAILED",
                                "path": "",
                                "message": "附件打包失败，本次交付未生成待审文件，线上版本保持不变",
                            }
                        ],
                    },
                }
                channel_state["revisions"].append(failed)
                self._save_state()
                self._audit(
                    "submission.pack_failed",
                    release=release,
                    channel=channel,
                    rev=rev_no,
                    actor=submitter,
                )
                return failed

            if package_dir is None or not Path(package_dir).is_dir():
                raise ReleaseRoomError(
                    "PACKAGE_NOT_FOUND",
                    f"试建包目录不存在：{package_dir}",
                    status=400,
                )

            # 取代本方上一份待审/已批准修订；另一通道的清单完全不触碰。
            for previous in channel_state["revisions"]:
                if previous["status"] in ("待审核", "已批准"):
                    previous["status"] = "已取代"
                    self._audit(
                        "revision.superseded",
                        release=release,
                        channel=channel,
                        rev=previous["rev"],
                        actor=submitter,
                        superseded_by=rev_no,
                    )

            rev_dir.mkdir(parents=True, exist_ok=True)
            shutil.copytree(package_dir, rev_dir, dirs_exist_ok=True)
            report = self.preflight(rev_dir)

            # 私有/排障附件隔离到 quarantine，绝不进入公开清单。
            quarantined: list[dict[str, Any]] = []
            public_names = {Path(item["path"]).name for item in report["manifest"]}
            for attachment in internal_attachments or []:
                source = Path(attachment)
                if not source.is_file():
                    raise ReleaseRoomError(
                        "ATTACHMENT_NOT_FOUND",
                        f"内部附件不存在：{source}",
                        status=400,
                    )
                q_dir = self.quarantine_root / release / channel / f"r{rev_no}"
                q_dir.mkdir(parents=True, exist_ok=True)
                target = q_dir / source.name
                shutil.copy2(source, target)
                same_name = source.name if source.name in public_names else None
                quarantined.append(
                    {
                        "name": source.name,
                        "size": target.stat().st_size,
                        "sha256": sha256_of(target),
                        "quarantine_path": str(target),
                        "same_name_public_file": same_name,
                        "reason": "内部排障附件，隔离交付，不随静态文件公开",
                    }
                )

            # 预检要明确指出“具体哪份静态文件会被公开”。
            public_files = []
            for item in report["manifest"]:
                public_files.append(
                    {
                        **item,
                        "public_url": f"/live/{channel}/{item['path']}",
                    }
                )
            revision = {
                "rev": rev_no,
                "channel": channel,
                "label": CHANNEL_LABELS[channel],
                "submitter": submitter,
                "created_at": now_iso(),
                "status": "待审核",
                "pack_failed": False,
                "note": note,
                "approval": None,
                "package_dir": str(rev_dir),
                "public_files": public_files,
                "public_file_count": len(public_files),
                "test_mapping_paths": [item["path"] for item in report["test_mappings"]],
                "quarantined_attachments": quarantined,
                "preflight": report,
            }
            channel_state["revisions"].append(revision)
            channel_state["active_rev"] = rev_no
            channel_state["submitter"] = submitter
            if channel_state["seat"]["holder"] is None:
                # 未预先指派审核席位时，首任交付人占位但仍须显式批准。
                channel_state["seat"]["holder"] = submitter
            self._save_state()
            self._audit(
                "submission.staged",
                release=release,
                channel=channel,
                rev=rev_no,
                actor=submitter,
                details={
                    "public_file_count": len(public_files),
                    "quarantined": [item["name"] for item in quarantined],
                    "test_mappings": revision["test_mapping_paths"],
                    "preflight_ok": report["ok"],
                },
            )
            return revision

    def get_revision(self, release: str, channel: str, rev: int) -> dict[str, Any]:
        with self.lock:
            record = self._require_release(release)
            self._require_channel(channel)
            for item in record["channels"][channel]["revisions"]:
                if item["rev"] == rev:
                    return item
            raise ReleaseRoomError(
                "UNKNOWN_REVISION", f"{channel} 第 {rev} 版修订不存在", status=404
            )

    # ------------------------------------------------------------- 审核席位
    def seat_view(self, release: str, channel: str) -> dict[str, Any]:
        with self.lock:
            record = self._require_release(release)
            self._require_channel(channel)
            state = record["channels"][channel]
            seat = dict(state["seat"])
            active = self._active_revision(record, channel)
            seat["channel"] = channel
            seat["channel_label"] = CHANNEL_LABELS[channel]
            seat["active_rev"] = state["active_rev"]
            seat["active_revision_status"] = active["status"] if active else None
            # 操作前即可见：当前谁能批准、资格是否已移交、旧签是否仅可查证。
            seat["who_may_approve"] = (
                [seat["holder"]] if seat["holder"] and active and active["status"] == "待审核" else []
            )
            seat["may_transfer"] = bool(
                active and active["status"] == "待审核" and not seat["transferred"]
            )
            return seat

    def grant_reviewer(self, release: str, channel: str, reviewer: str) -> dict[str, Any]:
        with self.lock:
            record = self._require_release(release)
            self._require_channel(channel)
            seat = record["channels"][channel]["seat"]
            if reviewer not in seat["eligible_reviewers"]:
                seat["eligible_reviewers"].append(reviewer)
            seat["history"].append(
                {"at": now_iso(), "action": "grant_eligibility", "actor": reviewer}
            )
            self._save_state()
            self._audit(
                "seat.eligible_granted",
                release=release,
                channel=channel,
                actor=reviewer,
            )
            return self.seat_view(release, channel)

    def transfer_seat(
        self, release: str, channel: str, from_name: str, to_name: str
    ) -> dict[str, Any]:
        with self.lock:
            record = self._require_release(release)
            self._require_channel(channel)
            state = record["channels"][channel]
            seat = state["seat"]
            active = self._active_revision(record, channel)
            if active is None or active["status"] != "待审核":
                raise ReleaseRoomError(
                    "SEAT_NOT_TRANSFERABLE",
                    "只有未生效的待审核修订可以移交复核席位",
                )
            if seat["transferred"]:
                raise ReleaseRoomError(
                    "SEAT_ALREADY_TRANSFERRED", "复核席位已移交，不能再次转交"
                )
            if from_name != seat["holder"]:
                raise ReleaseRoomError(
                    "SEAT_HOLDER_MISMATCH",
                    f"当前席位持有人是 {seat['holder']}，{from_name} 无权移交",
                    status=403,
                )
            if to_name not in seat["eligible_reviewers"]:
                raise ReleaseRoomError(
                    "REVIEWER_NOT_ELIGIBLE",
                    f"{to_name} 尚未获得接手待审交付的资格",
                    status=403,
                )
            previous = seat["holder"]
            seat["holder"] = to_name
            seat["transferred"] = True
            seat["history"].append(
                {
                    "at": now_iso(),
                    "action": "transfer",
                    "from": previous,
                    "to": to_name,
                    "rev": active["rev"],
                }
            )
            self._save_state()
            self._audit(
                "seat.transferred",
                release=release,
                channel=channel,
                rev=active["rev"],
                actor=from_name,
                details={"from": previous, "to": to_name},
            )
            return self.seat_view(release, channel)

    def approve(
        self, release: str, channel: str, rev: int, approver: str
    ) -> dict[str, Any]:
        with self.lock:
            record = self._require_release(release)
            self._require_channel(channel)
            state = record["channels"][channel]
            seat = state["seat"]
            revision = self.get_revision(release, channel, rev)
            if state["active_rev"] != rev or revision["status"] != "待审核":
                raise ReleaseRoomError(
                    "REVISION_NOT_PENDING",
                    f"第 {rev} 版不是当前待审核修订（已被取代或已审结）",
                )
            if revision.get("pack_failed"):
                raise ReleaseRoomError("PACK_FAILED", "打包失败的修订不能审核")
            if not revision["preflight"]["ok"]:
                raise ReleaseRoomError(
                    "PREFLIGHT_FAILED", "预检未通过的修订不能审核，请先重传合格文件"
                )
            if approver != seat["holder"]:
                # 冒签尝试留痕，但不改变任何状态。
                self._audit(
                    "approval.denied_attempt",
                    release=release,
                    channel=channel,
                    rev=rev,
                    actor=approver,
                    details={"reason": "not_seat_holder", "holder": seat["holder"]},
                )
                raise ReleaseRoomError(
                    "APPROVER_FORBIDDEN",
                    f"{approver} 不是 {CHANNEL_LABELS[channel]} 当前审核席位持有人，"
                    f"仅 {seat['holder']} 可批准；重传不能冒签",
                    status=403,
                )
            revision["approval"] = {"approver": approver, "at": now_iso(), "rev": rev}
            revision["status"] = "已批准"
            self._save_state()
            self._audit(
                "approval.granted",
                release=release,
                channel=channel,
                rev=rev,
                actor=approver,
                details={"submitter": revision["submitter"]},
            )
            return revision

    # ------------------------------------------------------------- 联合激活
    @staticmethod
    def _active_revision(record: dict[str, Any], channel: str) -> dict[str, Any] | None:
        state = record["channels"][channel]
        active_rev = state["active_rev"]
        if active_rev is None:
            return None
        return next(item for item in state["revisions"] if item["rev"] == active_rev)

    def activate(self, release: str, operator: str) -> dict[str, Any]:
        with self.lock:
            record = self._require_release(release)
            selected: dict[str, dict[str, Any]] = {}
            for channel in CHANNELS:
                revision = self._active_revision(record, channel)
                if revision is None:
                    raise ReleaseRoomError(
                        "JOINT_NOT_READY",
                        f"{CHANNEL_LABELS[channel]} 还没有交付修订，无法联合激活",
                    )
                if revision["status"] != "已批准":
                    raise ReleaseRoomError(
                        "JOINT_NOT_READY",
                        f"{CHANNEL_LABELS[channel]} 第 {revision['rev']} 版尚未审核通过，"
                        "两份清单都合格才能联合激活",
                    )
                selected[channel] = revision

            has_test_mapping = any(
                revision["test_mapping_paths"] for revision in selected.values()
            )
            if record["live"] is not None and has_test_mapping:
                # 最后传入的附件含测试映射：两个页面都保持上次获准发布的可用版本。
                self._audit(
                    "joint.activate_refused",
                    release=release,
                    actor=operator,
                    details={
                        "reason": "test_mapping_blocks_replacement",
                        "kept_joint_version": record["live"]["joint_version"],
                    },
                )
                raise ReleaseRoomError(
                    "TEST_MAPPING_BLOCKS_REPLACEMENT",
                    "待激活修订含测试映射，不能替换已上线版本；"
                    f"线上继续保持第 {record['live']['joint_version']} 联合版",
                )

            self._state["joint_seq"] += 1
            joint_no = self._state["joint_seq"]
            version_dir = self.version_root / f"j{joint_no}"
            for channel, revision in selected.items():
                target = version_dir / channel
                shutil.copytree(revision["package_dir"], target)
            joint_manifest = {
                "joint_version": joint_no,
                "release": release,
                "activated_at": now_iso(),
                "operator": operator,
                "contains_test_mapping": has_test_mapping,
                "channels": {
                    channel: {
                        "rev": revision["rev"],
                        "submitter": revision["submitter"],
                        "approver": revision["approval"]["approver"],
                        "approved_at": revision["approval"]["at"],
                        "public_files": revision["public_files"],
                        "quarantined_attachments": revision["quarantined_attachments"],
                        "test_mapping_paths": revision["test_mapping_paths"],
                    }
                    for channel, revision in selected.items()
                },
            }
            (version_dir / "joint-manifest.json").write_text(
                json.dumps(joint_manifest, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            # 原子切换符号链接；切换前的线上目录保持不动，失败即天然回退。
            pending = self.live_root / f".pending-j{joint_no}"
            if pending.is_symlink() or pending.exists():
                pending.unlink()
            os.symlink(
                os.path.relpath(version_dir, self.live_root), pending
            )
            os.replace(pending, self.live_root / "current")

            record["live"] = {
                "joint_version": joint_no,
                "activated_at": joint_manifest["activated_at"],
                "operator": operator,
                "contains_test_mapping": has_test_mapping,
                "revisions": {
                    channel: revision["rev"] for channel, revision in selected.items()
                },
                "people": {
                    channel: {
                        "submitter": revision["submitter"],
                        "approver": revision["approval"]["approver"],
                    }
                    for channel, revision in selected.items()
                },
            }
            self._save_state()
            self._audit(
                "joint.activated",
                release=release,
                actor=operator,
                details=record["live"],
            )
            return joint_manifest

    def live_manifest(self, release: str) -> dict[str, Any]:
        """值班人核对联合生效的两份清单：迟到/重传后随时可查人与文件。"""
        with self.lock:
            record = self._require_release(release)
            if record["live"] is None:
                return {"release": release, "live": None, "channels": {}}
            version_dir = self.version_root / f"j{record['live']['joint_version']}"
            saved = json.loads(
                (version_dir / "joint-manifest.json").read_text(encoding="utf-8")
            )
            return {"release": release, "live": record["live"], **saved}

    def public_release(self, record: dict[str, Any]) -> dict[str, Any]:
        """对外状态视图：席位、修订、预检摘要、线上指针全部可追溯。"""
        return {
            "release": record["release"],
            "opened_at": record["opened_at"],
            "note": record["note"],
            "live": record["live"],
            "channels": {
                channel: {
                    "label": state["label"],
                    "submitter": state["submitter"],
                    "active_rev": state["active_rev"],
                    "seat": state["seat"],
                    "revisions": [
                        {
                            "rev": item["rev"],
                            "submitter": item["submitter"],
                            "status": item["status"],
                            "pack_failed": item.get("pack_failed", False),
                            "created_at": item["created_at"],
                            "approval": item.get("approval"),
                            "public_file_count": item.get("public_file_count", 0),
                            "test_mapping_paths": item.get("test_mapping_paths", []),
                            "quarantined_attachments": [
                                {"name": q["name"], "same_name_public_file": q["same_name_public_file"]}
                                for q in item.get("quarantined_attachments", [])
                            ],
                            "preflight_ok": item.get("preflight", {}).get("ok"),
                            "preflight_issues": item.get("preflight", {}).get("issues", []),
                        }
                        for item in state["revisions"]
                    ],
                }
                for channel, state in record["channels"].items()
            },
        }

    def release_view(self, release: str) -> dict[str, Any]:
        with self.lock:
            return self.public_release(self._require_release(release))
