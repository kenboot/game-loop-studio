"""Publish files from a producer's private workspace under the scheduler's delivery lock."""
import os
import shutil
import time
from pathlib import Path
from tempfile import mkstemp

from . import delivery_access
from .production_boundary import asset_tree, check_job, check_write, game_references


REQUIRE_WRITE = "require_publication_write"
REPLAY = "_publication_replay"


class PublicationBlocked(ValueError):
    pass


def patterns(value):
    values = [value] if isinstance(value, str) else value or []
    for pattern in values:
        if not isinstance(pattern, str) or not pattern.strip() or ":" in pattern or Path(pattern).anchor or ".." in Path(pattern).parts:
            raise PublicationBlocked(f"交付清单含无效的相对路径：{pattern}")
    return list(values)


def plain_path(path):
    """Reject links in either tree before the host uses a worker-supplied name."""
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if part.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PublicationBlocked(f"交付路径含链接或重解析点：{part}")
    if any(":" in part or part == ".." for part in path.parts[1:]):
        raise PublicationBlocked(f"交付路径无效：{path}")


def matched(root, wanted):
    return {path for pattern in wanted for path in root.glob(pattern) if path.is_file()}


def temporary(parent):
    fd, path = mkstemp(prefix=".gls-publish-", dir=parent)
    os.close(fd)
    return Path(path)


def fingerprint(path):
    info = path.stat()
    return info.st_ino, info.st_size, info.st_mtime_ns


def review_attachments(result):
    return result.get("review_attachments", result.get("attachments", []))


def restore_evidence(recorded, reported, draft, target):
    """Recover a legacy receipt only when every difference was a verified publication path rewrite."""
    current = recorded.get("attachments", [])
    original = reported.get("attachments", [])
    if (recorded.get("verdict") != "PASS" or reported.get("verdict") != "PASS"
            or recorded.get("summary") != reported.get("summary") or len(current) != len(original)):
        raise PublicationBlocked("原始回件与已登记回件无法一一对应")
    restored = []
    for raw, saved in zip(original, current):
        source, destination = draft / raw, Path(saved)
        plain_path(source)
        if source.resolve() != destination.resolve():
            plain_path(destination)
            if (not source.is_relative_to(draft) or destination != target / source.relative_to(draft)
                    or delivery_access.sha256(source) != delivery_access.sha256(destination)):
                raise PublicationBlocked(f"附件无法与已登记的发布副本核对：{source}")
        restored.append(str(source.resolve()))
    return restored


def replay_request(item, stage):
    from .store import stored_metadata
    meta = item["metadata"] if "metadata" in item.keys() else None
    metadata = meta if isinstance(meta,dict) else stored_metadata(meta) or {}
    request = metadata.get(REPLAY)
    return request if isinstance(request, dict) and request.get("stage") == stage["id"] else None


def verified_build(db, item, flow):
    """Select the current production step's latest build with a following verification receipt."""
    import json
    from .workflow import absolute_delivery, entry, is_review, pass_path, skip, stages
    metadata = absolute_delivery(flow, json.loads(item["metadata"]))
    nodes = stages(flow)
    maker = None
    for stage in pass_path(nodes[entry(flow)], nodes):
        if delivery_access.producing(stage) and not skip(stage, metadata):
            maker = stage
        if stage["id"] == item["stage"]:
            break
    else:
        return None
    if not maker:
        return None
    subsequent = list(pass_path(nodes[maker["transitions"]["PASS"]], nodes)) if maker["transitions"].get("PASS") else []
    verified_by = next((s for s in subsequent if not skip(s,metadata)),None)
    if not verified_by or not (is_review(verified_by) or verified_by["kind"]=="script"
                               and "verify" in verified_by.get("required_capabilities",[])):
        return None
    result = db.execute("""SELECT id,result FROM stage_runs WHERE item=? AND stage=? AND status='COMPLETED'
                          AND verdict='PASS' ORDER BY id DESC LIMIT 1""",(item["id"],maker["id"])).fetchone()
    if not result or not json.loads(result["result"]).get("publication"):
        return None
    check = db.execute("""SELECT id FROM stage_runs WHERE item=? AND stage=? AND status='COMPLETED' AND verdict='PASS'
        AND id>? AND id<coalesce((SELECT min(id) FROM stage_runs WHERE item=? AND stage=? AND id>?), 9223372036854775807)
        ORDER BY id DESC LIMIT 1""",(item["id"],verified_by["id"],result["id"],item["id"],maker["id"],result["id"])).fetchone()
    return {"stage":maker["id"],"build":result["id"],"check":check["id"]} if check else None


def replay(home, job, folder, prior, check_cancel):
    """Publish the checked draft bytes again, under the same item and workspace locks."""
    from .workflow import absolute_delivery
    meta = absolute_delivery(job["flow"],job["item"]["metadata"])
    stage = job["stage"]
    target = Path(meta.get("delivery",""))
    root = delivery_access.write_roots(job["flow"]).get(stage.get("workdir"))
    if (not root or not target.is_absolute() or not target.resolve().is_relative_to(root.resolve())
            or target.resolve()==root.resolve() or stage.get("lock_scope")=="workspace" or not meta.get("outputs")):
        raise PublicationBlocked("重新发布需要本工单的独立交付目录和明确的输出清单")
    check_job(home,job["flow"],stage,meta)
    draft = Draft(home,job,folder,target,seed=False)
    original_draft = folder.parent / str(job["republish"]["build"]) / "delivery-draft"
    for record in prior["publication"]:
        original = Path(record["source"])
        plain_path(original)
        if not original.is_relative_to(original_draft):
            raise PublicationBlocked("已核验原件已移出原运行的草稿目录")
        relative = original.relative_to(original_draft)
        if Path(record["target"]) != target / relative:
            raise PublicationBlocked(f"本轮交付位置与已核验原件不一致：{relative}")
        if not original.is_file():
            original = target / relative
            plain_path(original)
        if not record.get("sha256") or delivery_access.sha256(original)!=record["sha256"]:
            raise PublicationBlocked(f"已核验原件的散列已变化：{relative}")
        if relative in draft.baseline and draft.baseline[relative]!=record["sha256"]:
            raise PublicationBlocked(f"正式目录已有不同版本，请先核对版本：{relative}")
        copy = draft.root / relative
        copy.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(original,copy)
        if delivery_access.sha256(copy)!=record["sha256"]:
            raise PublicationBlocked(f"复制后草稿与已核验原件不一致：{relative}")
    declared = matched(draft.root,draft.wanted)
    if not declared or any(not matched(draft.root,[pattern]) for pattern in draft.required):
        raise PublicationBlocked("已核验原件缺少当前工单声明的交付文件")
    if {p for p in draft.root.rglob("*") if p.is_file()} != declared:
        raise PublicationBlocked("已核验原件包含当前交付清单之外的文件")
    result = {"verdict":"PASS","summary":"已从核验通过的原件重新发布，并从正式路径读回核对",
              "attachments":review_attachments(prior), "republication":job["republish"]}
    result["publication"] = draft.publish(check_cancel, require_write=True)
    return result


class Draft:
    @classmethod
    def for_job(cls, home, job, folder, cwd):
        stage, item = job["stage"], job["item"]
        metadata = item["metadata"]
        delivery = metadata.get("delivery")
        if (job["worker"]["backend"] not in {"codex", "chatgptapi"} or not delivery_access.producing(stage)
                or not delivery or not metadata.get("outputs") or stage.get("lock_scope") == "workspace"):
            return None
        target = Path(delivery)
        root = delivery_access.write_roots(job["flow"]).get(stage.get("workdir"))
        if not root or not target.is_absolute() or target.resolve() != cwd or target.resolve() == root.resolve():
            return None
        return cls(home, job, folder, target)

    def __init__(self, home, job, folder, target, *, seed=True):
        self.root = folder.resolve() / "delivery-draft"
        self.target = target
        self.references = game_references(job["flow"])
        self.home = home
        item = job["item"]
        self.required = patterns(item["metadata"]["outputs"])
        self.wanted = self.required + patterns(job["stage"].get("changed_outputs"))
        self.siblings = item.get("shared_delivery", [])
        self.baseline = {}
        plain_path(self.target)
        check_write(self.target, home, self.references)
        self.root.mkdir()
        # Seed this item's contracted files. Older support files remain readable in the official directory.
        for source in sorted(matched(self.target, self.wanted)):
            plain_path(source)
            check_write(source, home, self.references)
            relative = source.relative_to(self.target)
            if self.siblings and self.claimed_by_peer(relative):
                raise PublicationBlocked(f"同目录另有工单声明同一交付文件：{relative}")
            if seed:
                copy = self.root / relative
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, copy)
            self.baseline[relative] = delivery_access.sha256(copy if seed else source)

    def claimed_by_peer(self, relative):
        # glob against the draft so overlapping patterns are detected for new files as well.
        return any(not peer["outputs"] or self.root / relative in matched(self.root, patterns(peer["outputs"]))
                   or self.target / relative in matched(self.target, patterns(peer["outputs"]))
                   for peer in self.siblings)

    def unlisted_updates(self, attachments, declared):
        """Find reported drafts that would leave a different version at the same official path."""
        candidates = set()
        for raw in attachments:
            path = Path(raw)
            if not path.is_relative_to(self.root):
                continue
            if path.is_dir():
                plain_path(path)
                counterpart = self.target / path.relative_to(self.root)
                if counterpart.is_dir():
                    plain_path(counterpart)
                    candidates.update(p for p in path.rglob("*") if p.is_file())
            else:
                candidates.add(path)
        conflicts = []
        for source in sorted(candidates - declared):
            relative = source.relative_to(self.root)
            target = self.target / relative
            if not source.is_file() or not target.is_file():
                continue
            plain_path(source)
            plain_path(target)
            if (source.stat().st_size != target.stat().st_size
                    or delivery_access.sha256(source) != delivery_access.sha256(target)):
                conflicts.append(relative.as_posix())
        return conflicts

    def publish(self, check_cancel, *, require_write=False, attachments=()):
        files = []
        transfers = {}
        missing = [pattern for pattern in self.required if not matched(self.root,[pattern])]
        if missing:
            raise PublicationBlocked(f"草稿缺少交付清单要求的文件：{'、'.join(missing)}")
        declared = matched(self.root, self.wanted)
        if conflicts := self.unlisted_updates(attachments, declared):
            raise PublicationBlocked("草稿更新了已有正式文件，但交付清单未包含："
                                     + "、".join(conflicts)
                                     + "。请把应正式发布的文件补入工作项 outputs，或为仅用于核对的材料使用独立文件名。")
        for source in sorted(declared):
            plain_path(source)
            relative = source.relative_to(self.root)
            if self.siblings and self.claimed_by_peer(relative):
                raise PublicationBlocked(f"同目录另有工单声明同一交付文件：{relative}")
            if not source.is_file() or not source.stat().st_size or source.stat().st_nlink != 1:
                raise PublicationBlocked(f"草稿中的成品须为非空普通文件：{relative}")
            target = self.target / relative
            plain_path(target)
            original = self.baseline.get(relative)
            digest = delivery_access.sha256(source)
            write = require_write or original != digest
            if write:
                asset_tree(source)
                check_write(target, self.home, self.references)
                transfers[source] = (target,digest,original)
            elif not target.is_file() or delivery_access.sha256(target) != original:
                raise PublicationBlocked(f"领单后正式文件已更新，请重新核对再发布：{target}")
            files.append({"source":str(source),"target":str(target),"sha256":digest,
                          "state":"published" if write else "unchanged"})
        writes = self.commit(transfers, check_cancel)
        for record in files:
            if evidence := writes.get(Path(record["target"])):
                record["write_evidence"] = evidence
        return files

    def commit(self, transfers, check_cancel):
        pending, backups, before, hashes, installed, temporary_files = {}, {}, {}, {}, [], set()
        evidence = {}
        try:
            # Stage both versions on the target volume so a failed install can restore the original bytes.
            for source, (target,digest,original) in transfers.items():
                plain_path(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                pending[target] = temporary(target.parent)
                temporary_files.add(pending[target])
                shutil.copyfile(source, pending[target])
                hashes[target] = digest
                if target.exists():
                    before[target] = fingerprint(target)
                    if delivery_access.sha256(target)!=original:
                        raise PublicationBlocked(f"发布前正式文件已更新：{target}")
                    backups[target] = temporary(target.parent)
                    temporary_files.add(backups[target])
                    shutil.copyfile(target, backups[target])
                elif original:
                    raise PublicationBlocked(f"发布前正式文件已移走：{target}")
            check_cancel()
            for target, pending_file in pending.items():
                plain_path(target)
                # A different program may have replaced this path while the drafts were being built.
                current = fingerprint(target) if target.exists() else None
                if current != before.get(target):
                    raise PublicationBlocked(f"发布期间正式文件已更新：{target}")
                os.replace(pending_file, target)
                installed.append(target)
                written_at = time.time()
                written = fingerprint(target)
                if delivery_access.sha256(target)!=hashes[target]:
                    raise PublicationBlocked(f"从正式路径读回的内容与草稿不一致：{target}")
                evidence[target] = {"operation":"atomic_replace","written_at":written_at,
                                    "bytes":written[1],"sha256":hashes[target],"readback":"PASS"}
        except (OSError, ValueError) as exc:
            failed = []
            for target in reversed(installed):
                backup = backups.get(target)
                try:
                    if backup:
                        os.replace(backup, target)
                    else:
                        target.unlink()
                except OSError:
                    if backup:
                        temporary_files.discard(backup)
                    failed.append(f"{target}（原件备份：{backup or '无原件'}）")
            if failed:
                raise PublicationBlocked(f"{exc}。以下文件回滚未完成：{'、'.join(failed)}") from exc
            raise
        finally:
            for path in temporary_files:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        return evidence
