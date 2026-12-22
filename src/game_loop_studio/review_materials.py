"""Editable review copies, scoped to the decision that will use them."""
from contextlib import closing
import csv
from io import StringIO
from pathlib import Path
import re
from shutil import copyfile
import time
from uuid import uuid4
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.utils.exceptions import InvalidFileException

from .store import data_dir, event, transaction


TABLE_FILES = {".csv", ".tsv", ".xlsx"}
NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z")
SUBMITTED_ACTIONS = ("answer","accept","approve","repair","return","rerun","project_review","republish")


class MaterialTable:
    def __init__(self, source, revision=None, *, snapshot=None):
        self.source = Path(source).resolve()
        self.path = Path(revision).resolve() if revision else self.source
        self.revision = str(self.path) if revision else None
        self.workbook = None
        self.edits = {}
        self.stamp = self.file_stamp() if snapshot is None else None
        if self.path.suffix.lower() == ".xlsx":
            try:
                self.workbook = load_workbook(self.path, rich_text=True)
            except (BadZipFile, InvalidFileException, KeyError, SyntaxError) as exc:
                raise ValueError("无法读取此 Excel 工作簿") from exc
            self.sheets = [sheet.title for sheet in self.workbook.worksheets]
        else:
            self.delimiter = "\t" if self.path.suffix.lower() == ".tsv" else ","
            if snapshot is not None:
                self.rows = list(csv.reader(StringIO(snapshot.removeprefix("\ufeff")), delimiter=self.delimiter))
            else:
                try:
                    with self.path.open(encoding="utf-8-sig", newline="") as stream:
                        self.rows = list(csv.reader(stream, delimiter=self.delimiter))
                except UnicodeDecodeError:
                    with self.path.open(encoding="gb18030", newline="") as stream:
                        self.rows = list(csv.reader(stream, delimiter=self.delimiter))
            self.columns = max((len(r) for r in self.rows), default=0)
            self.sheets = [self.source.stem]
        if self.stamp is not None and self.file_stamp() != self.stamp:
            raise ValueError(f"{self.source.name} 正在修改，请重新打开")

    def file_stamp(self):
        stat = self.path.stat()
        return stat.st_mtime_ns, stat.st_size

    def size(self, sheet):
        if self.workbook is None:
            return len(self.rows), self.columns
        ws = self.workbook[sheet]
        return ws.max_row, ws.max_column

    def original(self, sheet, row, col):
        if self.workbook is not None:
            return self.workbook[sheet].cell(row + 1, col + 1).value
        return self.rows[row][col] if col < len(self.rows[row]) else ""

    def value(self, sheet, row, col):
        key = sheet, row, col
        if key in self.edits:
            return self.edits[key]
        value = self.original(*key)
        return "" if value is None else str(value)

    def editable(self, sheet, row, col):
        if self.workbook is None:
            return row > 0
        cell = self.workbook[sheet].cell(row + 1, col + 1)
        return cell.data_type != "f" and not isinstance(cell, MergedCell)

    def edit(self, sheet, row, col, value):
        key = sheet, row, col
        old = self.original(*key)
        if value == ("" if old is None else str(old)):
            self.edits.pop(key, None)
        else:
            self.edits[key] = value

    def write(self, target):
        if self.file_stamp() != self.stamp:
            raise ValueError(f"{self.source.name} 已被修改，请重开材料再补录")
        if self.workbook is not None:
            with closing(load_workbook(self.path, rich_text=True)) as workbook:
                for (sheet, row, col), text in self.edits.items():
                    cell = workbook[sheet].cell(row + 1, col + 1)
                    if not text:
                        cell.value = None
                    elif cell.number_format != "@" and len(text) <= 16 and NUMBER.fullmatch(text):
                        cell.value = float(text) if "." in text else int(text)
                    else:
                        cell.value = text
                        cell.data_type = "s"
                workbook.save(target)
            return
        rows = [row.copy() for row in self.rows]
        for (_, row, col), value in self.edits.items():
            rows[row].extend([""] * (col + 1 - len(rows[row])))
            rows[row][col] = value
        with target.open("x", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream, delimiter=self.delimiter).writerows(rows)


def revisions(db, decision):
    return dict(db.execute("SELECT source,path FROM decision_materials WHERE decision=? ORDER BY source", (decision,)))


def submitted(db, item):
    """Previously submitted versions remain available after a worker reruns or another gate opens."""
    actions = ",".join("?" for _ in SUBMITTED_ACTIONS)
    return dict(db.execute(f"""SELECT m.source,m.path FROM decision_materials m JOIN decisions d ON d.id=m.decision
        WHERE d.item=? AND d.action IN ({actions}) ORDER BY d.resolved,d.id""", (item, *SUBMITTED_ACTIONS)))


def history(db, item):
    return db.execute("""SELECT v.*,d.action,d.resolved,m.path=v.path AS latest
        FROM decisions d JOIN decision_material_versions v ON d.id=v.decision
        LEFT JOIN decision_materials m ON m.decision=v.decision AND m.source=v.source
        WHERE d.item=? ORDER BY d.id DESC,v.saved DESC,v.source,v.path""", (item,)).fetchall()


def open_item(db, item, decision):
    row = db.execute("""SELECT i.project FROM decisions d JOIN work_items i ON i.id=d.item
                        WHERE d.id=? AND i.id=? AND d.resolved IS NULL""", (decision, item)).fetchone()
    if not row:
        raise ValueError("待决定事项已变更，请重新查看")
    return row["project"]


def withdraw(db, item, decision, path):
    with transaction(db):
        project = open_item(db, item, decision)
        changed = db.execute("DELETE FROM decision_materials WHERE decision=? AND path=?", (decision, path))
        if not changed.rowcount:
            raise ValueError("补录材料已变更，请重新查看")
        db.execute("UPDATE decision_material_versions SET withdrawn=? WHERE decision=? AND path=?",
                   (time.time(), decision, path))
        event(db, "CONTROL", f"决定 #{decision} 已撤销补录 {Path(path).name}", project, item)


def with_revisions(files, materials):
    if not materials:
        return files
    resolved = [materials.get(str(Path(path).resolve()), path) for path in files if isinstance(path, str) and path]
    return list(dict.fromkeys([*resolved, *materials.values()]))


def save(db, item, decision, tables=(), additions=()):
    changed = {str(table.source): (table.revision, table.write) for table in tables if table.edits}
    for path in additions:
        source = Path(path).resolve()
        if not source.is_file() or not source.stat().st_size:
            raise ValueError(f"请选择可读的非空文件：{source.name}")
        changed.setdefault(str(source), (None, lambda target, source=source: copyfile(source, target)))
    if not changed:
        return {**submitted(db, item), **revisions(db, decision)}
    made = []
    try:
        with transaction(db):
            project = open_item(db, item, decision)
            current = {**submitted(db, item), **revisions(db, decision)}
            for source, (revision, write) in changed.items():
                name = Path(source).name
                saved = current.get(source)
                # SQLite can keep a Windows 8.3 directory alias from an old session, while
                # MaterialTable opens the long name. Only a genuinely different revision conflicts.
                if saved != revision and (not saved or not revision or
                                          Path(saved).resolve() != Path(revision).resolve()):
                    raise ValueError(f"{name} 有更新的补录，请重新打开材料")
                folder = data_dir(db).resolve() / "review-materials" / str(item) / str(decision) / uuid4().hex
                folder.mkdir(parents=True)
                target = folder / name
                made.append(target)
                write(target)
                db.execute("""INSERT INTO decision_materials VALUES(?,?,?)
                    ON CONFLICT(decision,source) DO UPDATE SET path=excluded.path""", (decision, source, str(target)))
                db.execute("INSERT INTO decision_material_versions(decision,source,path,saved) VALUES(?,?,?,?)",
                           (decision, source, str(target), time.time()))
                current[source] = str(target)
            event(db, "CONTROL", f"决定 #{decision} 已保存 {len(changed)} 份补录材料", project, item)
            return current
    except BaseException:
        for target in made:
            target.unlink(missing_ok=True)
            target.parent.rmdir()
        raise
