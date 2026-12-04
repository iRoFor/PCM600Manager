# -*- coding: utf-8 -*-
"""
PCM600 Connectivity Manager
Управление модулями ABB PCM600.
Стратегия: Connectivity Package — только новейшая версия (заменяет предыдущие);
Module — все версии по возрастанию (со снятием/возвратом более новых при необходимости).
Только стандартная библиотека Python. Windows 10/11.
"""
import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import defaultdict
from ctypes import wintypes
from dataclasses import dataclass
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from tkinter.scrolledtext import ScrolledText

APP_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "PCM600Manager")
LOG_DIR = os.path.join(APP_DIR, "logs")
CACHE_FILE = os.path.join(APP_DIR, "cache.json")
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")
os.makedirs(LOG_DIR, exist_ok=True)

CREATE_NO_WINDOW = 0x08000000
CP_CATS = ("connpack", "base")          # категории, которые заменяют друг друга
KIND_RU = {"base": "CP-база", "connpack": "CP", "module": "Module",
           "addon": "Add-on", "doc": "Doc", "other": "прочее"}
TYPE_SETS = {
    "Все типы": ("base", "connpack", "module", "addon", "doc", "other"),
    "Connectivity Package": CP_CATS,
    "Module": ("module",),
    "CP + Module": CP_CATS + ("module",),
    "Аддоны и документы": ("addon", "doc"),
}

# ---------------------------------------------------------------- MSI API ---
ERROR_SUCCESS, ERROR_MORE_DATA, ERROR_NO_MORE_ITEMS = 0, 234, 259
_msi = ctypes.WinDLL("msi.dll")
H = ctypes.c_void_p
PH = ctypes.POINTER(H)
DW = wintypes.DWORD
PDW = ctypes.POINTER(DW)
W = ctypes.c_wchar_p

def _sig(name, args):
    f = getattr(_msi, name)
    f.argtypes = args
    f.restype = wintypes.UINT
    return f

MsiOpenDatabaseW      = _sig("MsiOpenDatabaseW",      [W, H, PH])
MsiDatabaseOpenViewW  = _sig("MsiDatabaseOpenViewW",  [H, W, PH])
MsiViewExecute        = _sig("MsiViewExecute",        [H, H])
MsiViewFetch          = _sig("MsiViewFetch",          [H, PH])
MsiRecordGetStringW   = _sig("MsiRecordGetStringW",   [H, wintypes.UINT, W, PDW])
MsiCloseHandle        = _sig("MsiCloseHandle",        [H])
MsiEnumProductsExW    = _sig("MsiEnumProductsExW",    [W, W, DW, DW, W, PDW, W, PDW])
MsiGetProductInfoExW  = _sig("MsiGetProductInfoExW",  [W, W, DW, W, W, PDW])

def _call_str(fn, *args):
    n = DW(0)
    r = fn(*args, None, ctypes.byref(n))
    if r == ERROR_SUCCESS and n.value == 0:
        return ""
    if r not in (ERROR_SUCCESS, ERROR_MORE_DATA):
        return None
    n.value += 1
    buf = ctypes.create_unicode_buffer(n.value)
    r = fn(*args, buf, ctypes.byref(n))
    return buf.value if r == ERROR_SUCCESS else None

def msi_properties(path):
    h = H()
    if MsiOpenDatabaseW(path, None, ctypes.byref(h)) != 0:
        return None
    props = {}
    try:
        v = H()
        if MsiDatabaseOpenViewW(h, "SELECT `Property`,`Value` FROM `Property`", ctypes.byref(v)) != 0:
            return None
        try:
            if MsiViewExecute(v, None) != 0:
                return None
            while True:
                rec = H()
                if MsiViewFetch(v, ctypes.byref(rec)) != 0:
                    break
                try:
                    k = _call_str(MsiRecordGetStringW, rec, 1)
                    val = _call_str(MsiRecordGetStringW, rec, 2)
                    if k:
                        props[k] = val or ""
                finally:
                    MsiCloseHandle(rec)
        finally:
            MsiCloseHandle(v)
    finally:
        MsiCloseHandle(h)
    return props

def enum_installed():
    out = []
    for i in range(100000):
        code = ctypes.create_unicode_buffer(39)
        ctx = DW()
        r = MsiEnumProductsExW(None, None, 7, i, code, ctypes.byref(ctx), None, None)
        if r == ERROR_NO_MORE_ITEMS:
            break
        if r == ERROR_SUCCESS:
            p = {"code": code.value, "ctx": ctx.value}
            for key, prop in (("name", "ProductName"), ("version", "VersionString"),
                              ("local", "LocalPackage"), ("publisher", "Publisher")):
                p[key] = _call_str(MsiGetProductInfoExW, code.value, None, ctx.value, prop) or ""
            out.append(p)
    return out

def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False

# ------------------------------------------------------- Версии и имена ----
def vkey(s):
    parts = (s or "").strip().split(".")
    out = []
    for p in parts[:4]:
        p = p.strip()
        if p.isdigit():
            out.append(int(p))
        elif p and p[0].isdigit():
            m = re.match(r"(\d+)([A-Za-z]*)", p)
            out.append(int(m.group(1)) * 100 + (ord(m.group(2)[0].upper()) - 64 if m.group(2) else 0))
        elif p and p[0].isalpha():
            out.append(90 + ord(p[0].upper()) - 64)
        else:
            out.append(0)
    return tuple(out) + (0,) * (4 - len(out))

VER_RE = re.compile(r"\bVer\.?\s*(\d+(?:\.\d+)*)", re.I)
DEVVER_RE = re.compile(r"\b(?:RE[A-Z]{1,2}\s*\d{3}(?:_IEC)?[ACR]?|[A-Z]{2,4}\s*\d{3}(?:_IEC)?[ACR]?)\s+(\d+(?:\.\d+)*[A-Za-z]?)")
SER_RE = re.compile(r"\b(500|601|610|611|615|620|630|640|650|670)\s*SERIES\b", re.I)
SERVERR_RE = re.compile(r"\bseries\s+(\d+(?:\.\d+)*)", re.I)

def package_version(name, relparts=(), msiver=""):
    cands = [name or ""] + list(relparts)
    for txt in cands:
        m = VER_RE.search(txt)
        if m:
            return m.group(1)
    m = DEVVER_RE.search(name or "")
    if m:
        v = m.group(1)
        if re.fullmatch(r"\d\d", v):
            v = v[0] + "." + v[1]
        elif re.fullmatch(r"\d[A-Za-z]", v):
            v = v[0] + "." + v[1]
        return v
    for txt in cands:
        m = SERVERR_RE.search(txt)
        if m:
            return m.group(1)
    for part in relparts:
        if re.fullmatch(r"\d+(?:\.\d+)+", part):
            return part
    return msiver or ""

SPECIALS = [
    ("SAM600-IO", "SAM600-IO"),
    ("GENERICIEC61850", "GenericIEC61850"),
    ("COMMCONN61850", "CommIEC61850"),
    ("COMMCONNLON", "CommLON"),
    ("COMMCONNSPA", "CommSPA"),
    ("LONCONNECTIVITY", "CommLON"),
    ("SPACONNECTIVITY", "CommSPA"),
    ("IEC61850CONNECTIVITY", "CommIEC61850"),
    ("SPACOM", "SPACOM"),
    ("RETROFIT", "Retrofit"),
    ("ECB", "RBX615"),
]
DEV_RE = re.compile(r"\b(RE[A-Z]{1,2}\s*\d{3}[ACR]?|[A-Z]{2,4}\s*\d{3}[ACR]?)\b")
BASE_LABELS = {"GenericIEC61850", "CommIEC61850", "CommLON", "CommSPA"}
CAT_RANK = {"base": 0, "connpack": 1, "module": 1, "addon": 2, "doc": 2, "other": 3}

def device_label(name, relparts=()):
    u = (name or "").upper()
    uc = re.sub(r"[\s_]", "", u)
    for k, lab in SPECIALS:
        if k in uc:
            return lab
    m = SER_RE.search(u)
    if m:
        return "Series" + m.group(1)
    if "BASE" in u:
        m2 = re.search(r"\b(650|670)\b", u)
        if m2:
            return "Series" + m2.group(1)
    m = DEV_RE.search(u)
    if m:
        return re.sub(r"\s+", "", m.group(1))
    for part in reversed(relparts):
        pu = part.upper()
        if re.fullmatch(r"[\d.]+", part):
            continue
        pc = re.sub(r"[\s_]", "", pu)
        for k, lab in SPECIALS:
            if k in pc:
                return lab
        m = DEV_RE.search(pu)
        if m:
            return re.sub(r"\s+", "", m.group(1))
    return "Прочее"

def name_variant(name):
    return "ANSI" if "ANSI" in (name or "").upper() else ""

def name_category(name, label):
    u = (name or "").upper()
    if "ADD-ON" in u or "ADDON" in u:
        return "addon"
    if "USER DOCUMENTATION" in u or "CONFIGURATION TEMPLATE" in u:
        return "doc"
    if "MODULE" in u:
        return "module"
    if "CONNECTIVITY PACKAGE" in u or "CONNPACK" in u:
        if label.startswith("Series") or label in BASE_LABELS:
            return "base"
        return "connpack"
    return "other"

def is_pcm_related(name):
    u = (name or "").upper()
    if "CONNECTIVITY PACKAGE" in u or "CONNPACK" in u:
        return True
    if "MODULE" in u and (u.startswith("ABB") or DEV_RE.search(u)):
        return True
    if ("ADD-ON" in u or "ADDON" in u) and ("ABB" in u or "RU" in u or re.search(r"\b(650|670)\b", u)):
        return True
    if ("USER DOCUMENTATION" in u or "CONFIGURATION TEMPLATE" in u) and (DEV_RE.search(u) or re.search(r"\b(650|670)\b", u)):
        return True
    return False

def is_pcm_core(name):
    u = (name or "").upper()
    return "PCM600" in u or "UPDATE MANAGER" in u

# --------------------------------------------------------------- Каталог ----
@dataclass
class Item:
    path: str
    name: str = ""
    code: str = ""
    ver: str = ""
    pver: str = ""
    upg: str = ""
    label: str = "Прочее"
    variant: str = ""
    cat: str = "other"
    series: str = "?"
    exe: bool = False
    dup: bool = False
    err: str = ""
    note: str = ""

    @property
    def v(self):
        return vkey(self.pver or self.ver)

    @property
    def family(self):
        return self.upg or "ID:%s|%s|%s" % (self.label, self.variant, self.cat)

    @property
    def disp(self):
        return self.label + (" " + self.variant if self.variant else "")

def load_cache():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_cache(c):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(c, f)
    except Exception:
        pass

def scan_catalog(root, progress_cb):
    paths = []
    for dirpath, dirnames, filenames in os.walk(root):
        for fn in filenames:
            if fn.lower().endswith((".msi", ".exe")) and not fn.startswith("~"):
                paths.append(os.path.join(dirpath, fn))
    paths.sort(key=lambda p: (len(p), p.lower()))
    cache = load_cache()
    items, by_code = [], {}
    total = len(paths)
    for n, path in enumerate(paths, 1):
        if n % 25 == 0 or n == total:
            progress_cb(n, total)
        rel = os.path.relpath(path, root)
        parts = rel.split(os.sep)
        series = parts[0] if len(parts) > 1 else "?"
        if path.lower().endswith(".exe"):
            base = os.path.splitext(os.path.basename(path))[0]
            if base.lower() in ("setup", "instmsi"):
                lab = device_label(" ".join(parts[:-1]), parts[:-1])
                nm = " ".join(parts[:-1]) or base
            else:
                nm = base
                lab = device_label(nm, parts[:-1])
            mv = re.search(r"(\d+(?:\.\d+)+)", nm)
            it = Item(path=path, name=nm, ver=mv.group(1) if mv else "",
                      pver=package_version(nm, parts[:-1], mv.group(1) if mv else ""),
                      label=lab, variant=name_variant(nm + " " + " ".join(parts)),
                      cat=name_category(nm, lab), series=series, exe=True)
            items.append(it)
            continue
        try:
            st = os.stat(path)
            key = [int(st.st_mtime), st.st_size]
            ent = cache.get(path)
            if ent and ent[2] and ent[0] == key[0] and ent[1] == key[1]:
                props = ent[2]
            else:
                props = msi_properties(path)
                if props:
                    cache[path] = [key[0], key[1], props]
        except OSError:
            props = None
        if not props:
            items.append(Item(path=path, name=os.path.basename(path),
                              series=series, err="не читается MSI"))
            continue
        code = props.get("ProductCode", "")
        nm = props.get("ProductName", os.path.basename(path))
        msiver = props.get("ProductVersion", "")
        lab = device_label(nm, parts[:-1])
        it = Item(path=path, name=nm, code=code, ver=msiver,
                  pver=package_version(nm, parts[:-1], msiver),
                  upg=props.get("UpgradeCode", ""),
                  label=lab, variant=name_variant(nm),
                  cat=name_category(nm, lab), series=series)
        if code and code in by_code:
            it.dup = True
        elif code:
            by_code[code] = it
        items.append(it)
    builds = defaultdict(list)
    for it in items:
        if not it.exe and not it.dup and not it.err and it.code:
            builds[(it.name.strip().upper(), it.pver or it.ver)].append(it)
    for group in builds.values():
        if len(group) > 1:
            best = max(group, key=lambda i: (vkey(i.ver), i.path))
            for it in group:
                if it is not best:
                    it.dup = True
                    it.note = "старая сборка того же модуля"
    save_cache(cache)
    return items, by_code

def inst_family(p, by_code):
    it = by_code.get(p["code"])
    if it:
        return it.family
    local = p.get("local")
    if local and os.path.isfile(local):
        props = msi_properties(local)
        if props and props.get("UpgradeCode"):
            return props["UpgradeCode"]
    lab = device_label(p["name"])
    return "ID:%s|%s|%s" % (lab, name_variant(p["name"]), name_category(p["name"], lab))

def inst_pver(p, by_code):
    it = by_code.get(p["code"])
    if it and it.pver:
        return it.pver
    return package_version(p.get("name", ""), (), p.get("version", ""))

def pick_targets(items, cp_newest_only):
    """CP -> только новейшая; Module и прочее -> все."""
    if not cp_newest_only:
        return list(items)
    cp = [i for i in items if i.cat in CP_CATS]
    rest = [i for i in items if i.cat not in CP_CATS]
    if cp:
        rest = rest + [max(cp, key=lambda i: (i.v, i.name))]
    return rest

# ------------------------------------------------------------------ План ----
@dataclass
class Op:
    action: str
    src: str = ""
    code: str = ""
    name: str = ""
    ver: str = ""
    why: str = ""
    item: object = None

def build_plan(selected, installed, by_code, cp_newest_only=True):
    if cp_newest_only:
        lines = defaultdict(list)
        for it in selected:
            if not it.exe and not it.dup and not it.err and it.code:
                lines[(it.disp, it.cat)].append(it)
        keep = set()
        for k, its in lines.items():
            if k[1] in CP_CATS:
                keep.add(max(its, key=lambda i: (i.v, i.name)).path)
            else:
                keep.update(i.path for i in its)
        selected = [it for it in selected if it.path in keep]
    fam_items = defaultdict(list)
    for it in selected:
        if it.exe or it.dup or it.err or not it.code:
            continue
        fam_items[it.family].append(it)
    inst_map = defaultdict(list)
    for p in installed:
        inst_map[inst_family(p, by_code)].append(p)

    ops = []
    def rank(f):
        its = fam_items[f]
        return (min(CAT_RANK.get(i.cat, 3) for i in its), its[0].series, its[0].disp)

    for fam in sorted(fam_items, key=rank):
        all_items = sorted(fam_items[fam], key=lambda it: (it.v, it.name))
        inst_here = inst_map.get(fam, [])
        only_cp = all(i.cat in CP_CATS for i in all_items)
        items = sorted(pick_targets(all_items, cp_newest_only), key=lambda it: (it.v, it.name))
        if cp_newest_only and only_cp and inst_here:
            max_inst = max(vkey(inst_pver(p, by_code)) for p in inst_here)
            if max_inst >= max(it.v for it in items):
                continue  # новее уже стоит, замены не требуется
        codes_here = {p["code"] for p in inst_here}
        missing = [it for it in items if it.code not in codes_here]
        if not missing:
            continue
        min_missing = min(it.v for it in missing)
        newer = [p for p in inst_here if vkey(inst_pver(p, by_code)) > min_missing]
        removable, stuck = [], []
        for p in sorted(newer, key=lambda p: vkey(inst_pver(p, by_code)), reverse=True):
            it = by_code.get(p["code"])
            src = it.path if it else (p["local"] if p.get("local") and os.path.isfile(p["local"]) else None)
            if src:
                removable.append((p, src))
            else:
                stuck.append(p)
        for p in stuck:
            ops.append(Op("note", name=p["name"], ver=inst_pver(p, by_code),
                          why="НЕТ файла для переустановки — старые версии этой линейки могут не встать"))
        if removable:
            for p, _ in removable:
                ops.append(Op("uninstall", code=p["code"], name=p["name"],
                              ver=inst_pver(p, by_code) or p["version"],
                              why="мешает установке более старой версии"))
            for it in items:
                ops.append(Op("install", src=it.path, code=it.code, name=it.name,
                              ver=it.pver or it.ver, why="установка по возрастанию версий", item=it))
            kept = {(i.name.strip().upper(), i.pver or i.ver) for i in items}
            for p, src in removable:
                it = by_code.get(p["code"])
                if it is not None and it.note and (it.name.strip().upper(), it.pver or it.ver) in kept:
                    continue
                ops.append(Op("install", src=src, code=p["code"], name=p["name"],
                              ver=inst_pver(p, by_code) or p["version"],
                              why="возврат снятой новой версии", item=it))
        else:
            for it in missing:
                if cp_newest_only and it.cat in CP_CATS:
                    why = "новейшая версия (CP заменяет предыдущие)"
                else:
                    why = "новая версия поверх старых"
                ops.append(Op("install", src=it.path, code=it.code, name=it.name,
                              ver=it.pver or it.ver, why=why, item=it))
    return ops

# -------------------------------------------------------------- Исполнитель -
def sanitize(s):
    return re.sub(r"[^0-9A-Za-zА-Яа-я._-]+", "_", s)[:80]

class Executor:
    def __init__(self, app, ops, verify):
        self.app = app
        self.ops = list(ops)
        self.verify = verify
        self.cancel = app.cancel
        self.reboot = False
        self.seq = 0
        self.runlog = open(os.path.join(LOG_DIR, "run_%s.log" % time.strftime("%Y%m%d_%H%M%S")),
                           "a", encoding="utf-8")

    def log(self, msg):
        line = time.strftime("%H:%M:%S ") + msg
        self.runlog.write(line + "\n")
        self.runlog.flush()
        self.app.q.put(("log", line))

    def prog(self, done, text):
        self.app.q.put(("prog", (done, len(self.ops), text)))

    def state(self, item, s):
        if item is not None:
            self.app.q.put(("state", (item.path, s)))

    def msiexec(self, args, tag):
        self.seq += 1
        cmd = ["msiexec"] + args + ["/qn", "/norestart"]
        if self.app.opt_verbose.get():
            cmd += ["/l*v", os.path.join(LOG_DIR, "%03d_%s.log" % (self.seq, sanitize(tag)))]
        self.log(">>> " + " ".join('"%s"' % a if " " in a else a for a in cmd))
        for attempt in range(4):
            if self.cancel.is_set():
                return -1
            rc = subprocess.run(cmd, creationflags=CREATE_NO_WINDOW).returncode
            if rc == 1618:
                self.log("   another installation in progress, жду 8 с (попытка %d/3)" % (attempt + 1))
                time.sleep(8)
                continue
            return rc
        return rc

    def do_install(self, op, snapshot, by_code, depth=0):
        if op.code and op.code in snapshot:
            self.log("уже установлен — пропуск: %s %s" % (op.name, op.ver))
            self.state(op.item, "установлен")
            return True
        self.state(op.item, "установка…")
        rc = self.msiexec(["/i", op.src], op.name)
        if rc in (0, 3010, 1641):
            if rc in (3010, 1641):
                self.reboot = True
            self.log("OK: %s %s%s" % (op.name, op.ver, " (нужна перезагрузка)" if rc != 0 else ""))
            snapshot[op.code] = {"code": op.code, "name": op.name, "version": op.ver,
                                 "local": "", "publisher": "", "ctx": 4}
            self.state(op.item, "установлен")
            return True
        if rc == 1638 and depth == 0:
            self.log("1638: стоит более новая версия. Применяю алгоритм снятия…")
            fresh = enum_installed()
            fam = None
            it = by_code.get(op.code)
            if it:
                fam = it.family
            blockers = [p for p in fresh
                        if (fam and inst_family(p, by_code) == fam)
                        and vkey(inst_pver(p, by_code)) > vkey(op.ver) and p["code"] != op.code]
            saved = []
            for p in sorted(blockers, key=lambda p: vkey(inst_pver(p, by_code)), reverse=True):
                b_it = by_code.get(p["code"])
                src = b_it.path if b_it else (p["local"] if p.get("local") and os.path.isfile(p["local"]) else None)
                if not src:
                    self.log("НЕТ файла для возврата %s — прерываю обход" % p["name"])
                    self.state(op.item, "ОШИБКА (блокирован)")
                    return False
                rc2 = self.msiexec(["/x", p["code"]], "REMOVE_" + p["name"])
                if rc2 not in (0, 1605, 3010, 1641):
                    self.log("не удалось снять %s (rc=%s)" % (p["name"], rc2))
                    self.state(op.item, "ОШИБКА (блокирован)")
                    return False
                saved.append((p, src))
            ok = self.do_install(op, snapshot, by_code, depth + 1)
            for p, src in sorted(saved, key=lambda t: vkey(inst_pver(t[0], by_code))):
                rop = Op("install", src=src, code=p["code"], name=p["name"],
                         ver=inst_pver(p, by_code) or p["version"], why="возврат",
                         item=by_code.get(p["code"]))
                self.ops.append(rop)
                self.do_install(rop, snapshot, by_code, depth + 1)
            return ok
        self.log("ОШИБКА rc=%s: %s (подробности в логе MSI)" % (rc, op.name))
        self.state(op.item, "ОШИБКА rc=%s" % rc)
        return False

    def do_uninstall(self, op, snapshot):
        if op.code not in snapshot:
            self.log("уже отсутствует — пропуск: %s" % op.name)
            return True
        rc = self.msiexec(["/x", op.code], "REMOVE_" + op.name)
        if rc in (0, 1605, 3010, 1641):
            if rc in (3010, 1641):
                self.reboot = True
            self.log("СНЯТ: %s %s" % (op.name, op.ver))
            snapshot.pop(op.code, None)
            self.state(op.item, "отсутствует")
            return True
        self.log("ОШИБКА удаления rc=%s: %s" % (rc, op.name))
        self.state(op.item, "ОШИБКА удаления rc=%s" % rc)
        return False

    def run(self):
        by_code = self.app.by_code
        initial = enum_installed()
        snapshot = {p["code"]: p for p in initial}
        initial_pcm = {p["code"] for p in initial if is_pcm_related(p["name"]) or p["code"] in by_code}
        removed_intentionally = set()
        done = 0
        self.log("=== Старт: операций в плане: %d ===" % len(self.ops))
        idx = 0
        while idx < len(self.ops):
            if self.cancel.is_set():
                self.log("=== ОТМЕНА пользователем (текущий пакет дождён) ===")
                break
            op = self.ops[idx]
            idx += 1
            done += 1
            self.prog(done, "%s %s %s" % (op.action, op.name, op.ver))
            if op.action == "note":
                self.log("ВНИМАНИЕ: %s %s — %s" % (op.name, op.ver, op.why))
                continue
            if op.action == "install":
                self.do_install(op, snapshot, by_code)
            elif op.action == "uninstall":
                if self.do_uninstall(op, snapshot):
                    removed_intentionally.add(op.code)
        self.log("=== Итоговая сверка установленного ===")
        final = enum_installed()
        final_codes = {p["code"] for p in final}
        problems = []
        if self.verify:
            expected = {op.code for op in self.ops if op.action == "install" and op.code}
            for c in expected - final_codes:
                nm = by_code[c].name if c in by_code else c
                problems.append("НЕ установлен: %s" % nm)
                if c in by_code:
                    self.state(by_code[c], "ОШИБКА: не установлен")
            vanished = initial_pcm - final_codes - removed_intentionally
            for c in vanished:
                p = next((x for x in initial if x["code"] == c), None)
                nm = p["name"] if p else c
                replaced = False
                if p:
                    fam = inst_family(p, by_code)
                    old_v = (vkey(inst_pver(p, by_code)), vkey(p.get("version", "")))
                    for q in final:
                        if q["code"] != c and inst_family(q, by_code) == fam \
                                and (vkey(inst_pver(q, by_code)), vkey(q.get("version", ""))) > old_v:
                            replaced = True
                            break
                if replaced:
                    self.log("заменён более новой версией (ожидаемо для CP): %s" % nm)
                else:
                    problems.append("ИСЧЕЗ (MSI мог сам удалить старую версию): %s" % nm)
        for s in problems:
            self.log("!!! " + s)
        self.app.q.put(("inst_refresh", None))
        self.runlog.close()
        self.app.q.put(("finished", {"reboot": self.reboot, "problems": problems,
                                     "cancelled": self.cancel.is_set()}))

# -------------------------------------------------------------------- GUI ---
class App:
    def __init__(self, root):
        self.root = root
        root.title("PCM600 Connectivity Manager")
        root.geometry("1280x800")
        root.minsize(1040, 660)
        self.q = queue.Queue()
        self.cancel = threading.Event()
        self.running = False
        self.exit_requested = False
        self.items = []
        self.by_code = {}
        self.installed = []
        self.checked = set()
        self.leaf = {}
        self.leaf_id = {}
        self.children = defaultdict(list)
        self.parent = {}
        self.settings = self.load_settings()

        self.opt_verbose = tk.BooleanVar(value=self.settings.get("verbose", True))
        self.opt_exe = tk.BooleanVar(value=self.settings.get("exe", False))
        self.opt_all_programs = tk.BooleanVar(value=False)
        self.opt_cp_newest = tk.BooleanVar(value=self.settings.get("cp_newest", True))
        self.exe_args = tk.StringVar(value=self.settings.get("exe_args", '/s /v"/qn /norestart"'))

        self.build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.poll)
        if self.settings.get("root_path"):
            self.path_var.set(self.settings["root_path"])
        self.refresh_installed_async()

    def build_ui(self):
        top = ttk.Frame(self.root, padding=6)
        top.pack(fill="x")
        ttk.Label(top, text="Каталог пакетов:").pack(side="left")
        self.path_var = tk.StringVar(value=r"I:\Install\ABB\ABB\IEDConnPack")
        ttk.Entry(top, textvariable=self.path_var).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(top, text="Обзор…", command=self.browse).pack(side="left")
        self.btn_scan = ttk.Button(top, text="Сканировать", command=self.scan_async)
        self.btn_scan.pack(side="left", padx=6)
        if not is_admin():
            fr = ttk.Frame(self.root, padding=(6, 0, 6, 4))
            fr.pack(fill="x")
            ttk.Label(fr, foreground="#b00000",
                      text="Нет прав администратора — установка/удаление работать не будут.").pack(side="left")
            ttk.Button(fr, text="Перезапустить от администратора",
                       command=self.elevate).pack(side="left", padx=8)

        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=6, pady=4)
        self.tab_cat = ttk.Frame(self.nb)
        self.tab_inst = ttk.Frame(self.nb)
        self.tab_log = ttk.Frame(self.nb)
        self.nb.add(self.tab_cat, text="Каталог и установка")
        self.nb.add(self.tab_inst, text="Установленные модули")
        self.nb.add(self.tab_log, text="Журнал")
        self.build_catalog_tab()
        self.build_installed_tab()
        self.build_log_tab()

        bottom = ttk.Frame(self.root, padding=6)
        bottom.pack(fill="x")
        self.progress = ttk.Progressbar(bottom, mode="determinate")
        self.progress.pack(side="left", fill="x", expand=True)
        self.status = ttk.Label(bottom, text="Готово", width=60, anchor="w")
        self.status.pack(side="left", padx=8)
        self.btn_cancel = ttk.Button(bottom, text="Отмена", state="disabled",
                                     command=lambda: self.cancel.set())
        self.btn_cancel.pack(side="left")

    def build_catalog_tab(self):
        bar = ttk.Frame(self.tab_cat, padding=4)
        bar.pack(fill="x")
        ttk.Button(bar, text="Отметить все", command=lambda: self.check_all(True)).pack(side="left")
        ttk.Button(bar, text="Снять все", command=lambda: self.check_all(False)).pack(side="left", padx=4)
        ttk.Button(bar, text="Только отсутствующие", command=self.check_missing).pack(side="left")
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Checkbutton(bar, text="Подробные логи MSI", variable=self.opt_verbose).pack(side="left")
        ttk.Checkbutton(bar, text="EXE, ключи:", variable=self.opt_exe).pack(side="left", padx=(10, 2))
        ttk.Entry(bar, textvariable=self.exe_args, width=24).pack(side="left")
        self.btn_plan = ttk.Button(bar, text="Построить план и установить…", command=self.show_plan)
        self.btn_plan.pack(side="right")

        bar2 = ttk.Frame(self.tab_cat, padding=(4, 0, 4, 4))
        bar2.pack(fill="x")
        ttk.Label(bar2, text="Устройство:").pack(side="left")
        self.cat_filter = ttk.Combobox(bar2, state="readonly", width=24, values=["Все устройства"])
        self.cat_filter.set("Все устройства")
        self.cat_filter.pack(side="left", padx=6)
        self.cat_filter.bind("<<ComboboxSelected>>", lambda e: self.refill_catalog())
        ttk.Label(bar2, text="Тип:").pack(side="left", padx=(10, 2))
        self.cat_type = ttk.Combobox(bar2, state="readonly", width=22, values=list(TYPE_SETS))
        self.cat_type.set(self.settings.get("cat_type", "Все типы"))
        self.cat_type.pack(side="left")
        self.cat_type.bind("<<ComboboxSelected>>", lambda e: self.refill_catalog())
        ttk.Separator(bar2, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Checkbutton(bar2, text="CP — только новейшая версия",
                        variable=self.opt_cp_newest).pack(side="left")

        cols = ("chk", "kind", "ver", "state", "pname")
        self.tree = ttk.Treeview(self.tab_cat, columns=cols, selectmode="browse")
        self.tree.heading("#0", text="Серия / устройство / версия из папки")
        self.tree.heading("chk", text="✓")
        self.tree.heading("kind", text="Тип")
        self.tree.heading("ver", text="Версия пакета")
        self.tree.heading("state", text="Состояние")
        self.tree.heading("pname", text="Имя продукта (из MSI)")
        self.tree.column("#0", width=330, minwidth=220)
        self.tree.column("chk", width=54, minwidth=54, anchor="center", stretch=False)
        self.tree.column("kind", width=90, anchor="center", stretch=False)
        self.tree.column("ver", width=110, anchor="center", stretch=False)
        self.tree.column("state", width=150, anchor="w", stretch=False)
        self.tree.column("pname", width=430, anchor="w")
        vsb = ttk.Scrollbar(self.tab_cat, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        vsb.pack(side="left", fill="y", pady=4)
        self.tree.bind("<Button-1>", self.on_tree_click)
        self.tree.bind("<<TreeviewSelect>>", self.on_tree_select)

    def build_installed_tab(self):
        bar = ttk.Frame(self.tab_inst, padding=4)
        bar.pack(fill="x")
        ttk.Label(bar, text="Устройство:").pack(side="left")
        self.filter_dev = ttk.Combobox(bar, state="readonly", width=22, values=["Все"])
        self.filter_dev.set("Все")
        self.filter_dev.pack(side="left", padx=4)
        self.filter_dev.bind("<<ComboboxSelected>>", lambda e: self.fill_installed())
        ttk.Label(bar, text="Поиск:").pack(side="left", padx=(10, 2))
        self.search_var = tk.StringVar()
        ent = ttk.Entry(bar, textvariable=self.search_var, width=28)
        ent.pack(side="left")
        self.search_var.trace_add("write", lambda *a: self.fill_installed())
        ttk.Checkbutton(bar, text="Все программы Windows", variable=self.opt_all_programs,
                        command=self.fill_installed).pack(side="left", padx=10)
        ttk.Button(bar, text="Обновить", command=self.refresh_installed_async).pack(side="left")
        self.btn_del_sel = ttk.Button(bar, text="Удалить выбранные", command=self.uninstall_selected)
        self.btn_del_sel.pack(side="right", padx=4)
        self.btn_cleanup = ttk.Button(bar, text="Полная очистка PCM600…", command=self.cleanup_dialog)
        self.btn_cleanup.pack(side="right")

        cols = ("dev", "name", "ver", "msi", "pub", "ctx", "code")
        self.itree = ttk.Treeview(self.tab_inst, columns=cols, selectmode="extended")
        heads = {"dev": ("Устройство", 110), "name": ("Наименование", 400),
                 "ver": ("Версия пакета", 110), "msi": ("Версия MSI", 90),
                 "pub": ("Издатель", 120), "ctx": ("Контекст", 80), "code": ("ProductCode", 240)}
        self.itree.heading("#0", text="")
        self.itree.column("#0", width=0, stretch=False)
        for c, (t, w) in heads.items():
            self.itree.heading(c, text=t, command=lambda cc=c: self.sort_installed(cc))
            self.itree.column(c, width=w, anchor="w")
        vsb = ttk.Scrollbar(self.tab_inst, orient="vertical", command=self.itree.yview)
        self.itree.configure(yscrollcommand=vsb.set)
        self.itree.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        vsb.pack(side="left", fill="y", pady=4)
        self._sort_state = {}

    def build_log_tab(self):
        bar = ttk.Frame(self.tab_log, padding=4)
        bar.pack(fill="x")
        ttk.Button(bar, text="Открыть папку логов",
                   command=lambda: os.startfile(LOG_DIR)).pack(side="left")
        ttk.Button(bar, text="Сохранить журнал…", command=self.save_journal).pack(side="left", padx=6)
        ttk.Button(bar, text="Очистить окно", command=lambda: self.journal.delete("1.0", "end")).pack(side="left")
        self.journal = ScrolledText(self.tab_log, height=10, state="disabled",
                                    font=("Consolas", 9), wrap="none")
        self.journal.pack(fill="both", expand=True, padx=4, pady=4)

    def jlog(self, line):
        self.journal.configure(state="normal")
        self.journal.insert("end", line + "\n")
        self.journal.see("end")
        self.journal.configure(state="disabled")

    def save_journal(self):
        p = filedialog.asksaveasfilename(defaultextension=".txt",
                                         filetypes=[("Текст", "*.txt")])
        if p:
            with open(p, "w", encoding="utf-8") as f:
                f.write(self.journal.get("1.0", "end"))

    def browse(self):
        d = filedialog.askdirectory(initialdir=self.path_var.get() or "C:\\")
        if d:
            self.path_var.set(os.path.normpath(d))

    def elevate(self):
        script = os.path.abspath(sys.argv[0])
        params = '"%s"' % script
        ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
        self.exit_requested = True
        self.root.destroy()

    def load_settings(self):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def save_settings(self):
        s = {"root_path": self.path_var.get(), "verbose": self.opt_verbose.get(),
             "exe": self.opt_exe.get(), "exe_args": self.exe_args.get(),
             "cp_newest": self.opt_cp_newest.get(),
             "cat_type": self.cat_type.get()}
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(s, f)
        except Exception:
            pass

    def on_close(self):
        if self.running:
            if not messagebox.askyesno("Выход", "Идёт установка. Прервать после текущего пакета и выйти?"):
                return
            self.cancel.set()
            self.exit_requested = True
            self.status.configure(text="Завершаю текущий пакет…")
            return
        self.save_settings()
        self.root.destroy()

    def scan_async(self):
        root = self.path_var.get().strip()
        if not os.path.isdir(root):
            messagebox.showerror("Ошибка", "Каталог не найден:\n" + root)
            return
        self.save_settings()
        self.btn_scan.configure(state="disabled")
        self.status.configure(text="Сканирование…")

        def work():
            items, by_code = scan_catalog(root, lambda n, t: self.q.put(("prog", (n, t, "Сканирование MSI"))))
            inst = enum_installed()
            self.q.put(("scan_done", (items, by_code, inst)))
        threading.Thread(target=work, daemon=True).start()

    def fill_catalog(self, reset_checks=True):
        self.tree.delete(*self.tree.get_children())
        self.leaf.clear(); self.leaf_id.clear(); self.children.clear(); self.parent.clear()
        if reset_checks:
            self.checked = set()
        inst_codes = {p["code"] for p in self.installed}
        groups = defaultdict(lambda: defaultdict(list))
        allowed = self.type_cats()
        for it in self.items:
            if it.cat in allowed:
                groups[it.series][it.disp].append(it)

        def ser_key(s):
            return (0, int(s)) if s.isdigit() else (1, s)

        devfilter = self.cat_filter.get()
        for ser in sorted(groups, key=ser_key):
            devs = sorted(groups[ser])
            if devfilter != "Все устройства":
                devs = [d for d in devs if d == devfilter]
                if not devs:
                    continue
            sid = self.tree.insert("", "end", text=ser, open=False, values=("☐", "", "", "", ""))
            self.children[""].append(sid)
            for disp in devs:
                did = self.tree.insert(sid, "end", text=disp, open=False, values=("☐", "", "", "", ""))
                self.children[sid].append(did); self.parent[did] = sid
                for it in sorted(groups[ser][disp], key=lambda x: (x.v, x.name)):
                    if it.err:
                        state, kind = it.err, "ошибка"
                    elif it.dup:
                        state, kind = (it.note or "дубликат"), KIND_RU.get(it.cat, it.cat)
                    elif it.exe:
                        state, kind = "EXE — вручную", "EXE"
                    elif it.code in inst_codes:
                        state, kind = "установлен", KIND_RU.get(it.cat, it.cat)
                    else:
                        state, kind = "отсутствует", KIND_RU.get(it.cat, it.cat)
                    folder_ver = os.path.basename(os.path.dirname(os.path.dirname(it.path))) \
                        if not it.exe else os.path.basename(it.path)
                    lid = self.tree.insert(did, "end", text=folder_ver,
                                           values=("☐", kind, it.pver or it.ver, state, it.name))
                    self.children[did].append(lid); self.parent[lid] = did
                    self.leaf[lid] = it; self.leaf_id[it.path] = lid
                    if it.path in self.checked:
                        self.tree.set(lid, "chk", "☑")
                self.update_branch(did)
            self.update_branch(sid)
        all_devs = sorted({d for s in groups.values() for d in s})
        cur = self.cat_filter.get()
        self.cat_filter.configure(values=["Все устройства"] + all_devs)
        if cur not in ["Все устройства"] + all_devs:
            self.cat_filter.set("Все устройства")
        if reset_checks:
            self.check_missing()
        self.refresh_marks()
        self.status.configure(text="Найдено пакетов: %d (MSI: %d); показано: %d" %
                              (len(self.items), sum(1 for i in self.items if not i.exe), len(self.leaf)))

    def type_cats(self):
        return set(TYPE_SETS.get(self.cat_type.get(), TYPE_SETS["Все типы"]))
    
    def refill_catalog(self):
        if self.items:
            self.fill_catalog(reset_checks=False)

    def on_tree_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        if self.tree.identify_column(event.x) != "#1":
            return
        row = self.tree.identify_row(event.y)
        if not row:
            return
        if row in self.leaf:
            it = self.leaf[row]
            if not self.checkable(it):
                return
            if it.path in self.checked:
                self.checked.discard(it.path)
                self.tree.set(row, "chk", "☐")
            else:
                self.checked.add(it.path)
                self.tree.set(row, "chk", "☑")
        else:
            leaves = [l for l in self.desc_leaves(row) if self.checkable(self.leaf[l])]
            if not leaves:
                return
            target = not all(self.leaf[l].path in self.checked for l in leaves)
            for l in leaves:
                if target:
                    self.checked.add(self.leaf[l].path)
                    self.tree.set(l, "chk", "☑")
                else:
                    self.checked.discard(self.leaf[l].path)
                    self.tree.set(l, "chk", "☐")
        self.refresh_marks()

    def desc_leaves(self, node):
        out = []
        stack = list(self.children.get(node, []))
        while stack:
            n = stack.pop()
            if n in self.leaf:
                out.append(n)
            else:
                stack.extend(self.children.get(n, []))
        return out

    def checkable(self, it):
        return not (it.dup or it.err or (it.exe and not self.opt_exe.get()))

    def update_branch(self, node):
        leaves = [l for l in self.desc_leaves(node) if self.checkable(self.leaf[l])]
        if not leaves:
            self.tree.set(node, "chk", "☐")
            return
        n = sum(1 for l in leaves if self.leaf[l].path in self.checked)
        mark = "☑" if n == len(leaves) else ("☐" if n == 0 else "☒")
        self.tree.set(node, "chk", mark)

    def refresh_marks(self):
        for node in list(self.children):
            if node:
                self.update_branch(node)

    def check_all(self, val):
        for lid, it in self.leaf.items():
            if not self.checkable(it):
                continue
            if val:
                self.checked.add(it.path)
                self.tree.set(lid, "chk", "☑")
            else:
                self.checked.discard(it.path)
                self.tree.set(lid, "chk", "☐")
        self.refresh_marks()

    def check_missing(self):
        self.check_all(False)
        inst_codes = {p["code"] for p in self.installed}
        cp_newest = self.opt_cp_newest.get()
        cand = [it for it in self.leaf.values()
                if not it.exe and not it.dup and not it.err and it.code and it.code not in inst_codes]
        newest = {}
        if cp_newest:
            line_all = defaultdict(list)
            for it in self.items:
                if not it.exe and not it.dup and not it.err and it.code:
                    line_all[(it.disp, it.cat)].append(it)
            newest = {k: max(its, key=lambda i: (i.v, i.name)) for k, its in line_all.items()}
        lines = defaultdict(list)
        for it in cand:
            lines[(it.disp, it.cat)].append(it)
        chosen = []
        for key, its in lines.items():
            if not cp_newest:
                chosen += its
                continue
            chosen += [i for i in its if i.cat not in CP_CATS]
            if any(i.cat in CP_CATS for i in its):
                top = newest.get(key)
                if top is not None and top.code not in inst_codes and top.path in self.leaf_id:
                    chosen.append(top)
        for it in chosen:
            self.checked.add(it.path)
            lid = self.leaf_id.get(it.path)
            if lid:
                self.tree.set(lid, "chk", "☑")
        self.refresh_marks()

    def on_tree_select(self, _):
        sel = self.tree.selection()
        if sel and sel[0] in self.leaf:
            self.status.configure(text=self.leaf[sel[0]].path)

    def refresh_installed_async(self):
        def work():
            inst = enum_installed()
            self.q.put(("inst_done", inst))
        threading.Thread(target=work, daemon=True).start()

    def pcm_installed(self):
        codes = set(self.by_code)
        return [p for p in self.installed
                if self.opt_all_programs.get() or is_pcm_related(p["name"]) or p["code"] in codes]

    def fill_installed(self):
        self.itree.delete(*self.itree.get_children())
        rows = self.pcm_installed()
        devfilter = self.filter_dev.get()
        s = self.search_var.get().lower().strip()
        devs = set()
        for p in rows:
            it = self.by_code.get(p["code"])
            dev = it.disp if it else device_label(p["name"]) + \
                  (" " + name_variant(p["name"]) if name_variant(p["name"]) else "")
            devs.add(dev)
            if devfilter != "Все" and dev != devfilter:
                continue
            if s and s not in (p["name"] + " " + p["version"] + " " + p["code"]).lower():
                continue
            ctx = {4: "машина", 2: "пользов.", 1: "управл."}.get(p["ctx"], str(p["ctx"]))
            pv = inst_pver(p, self.by_code) or p["version"]
            self.itree.insert("", "end", values=(dev, p["name"] or "(имя недоступно)",
                                                 pv, p["version"], p["publisher"], ctx, p["code"]))
        cur = self.filter_dev.get()
        self.filter_dev.configure(values=["Все"] + sorted(devs))
        if cur not in ["Все"] + sorted(devs):
            self.filter_dev.set("Все")

    def sort_installed(self, col):
        rev = self._sort_state.get(col, False)
        rows = [(self.itree.set(k, col), k) for k in self.itree.get_children()]
        keyf = (lambda t: vkey(t[0])) if col in ("ver", "msi") else (lambda t: t[0].lower())
        rows.sort(key=keyf, reverse=rev)
        for i, (_, k) in enumerate(rows):
            self.itree.move(k, "", i)
        self._sort_state[col] = not rev

    def uninstall_selected(self):
        sel = self.itree.selection()
        if not sel:
            messagebox.showinfo("Удаление", "Выделите строки (Ctrl/Shift + клик).")
            return
        ops = []
        for k in sel:
            v = self.itree.item(k, "values")
            ops.append(Op("uninstall", code=v[6], name=v[1], ver=v[2], why="выборочное удаление"))
        if not messagebox.askyesno("Подтверждение", "Удалить выбранных пакетов: %d?" % len(ops)):
            return
        self.start_ops(ops, verify=False)

    def cleanup_dialog(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("Полная очистка модулей PCM600")
        dlg.geometry("960x600")
        dlg.minsize(760, 440)
        dlg.transient(self.root); dlg.grab_set()
        ttk.Label(dlg, padding=6, text="Отмечены модули, распознанные как связанные с PCM600. "
                  "Проверьте список перед удалением!").pack(fill="x")
        incl_core = tk.BooleanVar(value=False)
        ttk.Checkbutton(dlg, text="Включая сам PCM600 и Update Manager (опасно)",
                        variable=incl_core,
                        command=lambda: fill()).pack(anchor="w", padx=6)
        cols = ("chk", "name", "ver", "pub")
        tv = ttk.Treeview(dlg, columns=cols)
        tv.heading("#0", text=""); tv.column("#0", width=0, stretch=False)
        tv.heading("chk", text="✓"); tv.column("chk", width=54, minwidth=54, anchor="center", stretch=False)
        tv.heading("name", text="Наименование"); tv.column("name", width=460)
        tv.heading("ver", text="Версия пакета"); tv.column("ver", width=110)
        tv.heading("pub", text="Издатель"); tv.column("pub", width=180)
        vsb = ttk.Scrollbar(dlg, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=vsb.set)
        marked = {}
        rows_by_id = {}

        def fill():
            tv.delete(*tv.get_children())
            marked.clear(); rows_by_id.clear()
            for p in sorted(self.installed, key=lambda x: x["name"].lower()):
                rel = is_pcm_related(p["name"]) or p["code"] in self.by_code
                core = is_pcm_core(p["name"])
                abb = "ABB" in (p["publisher"] or "").upper()
                if core and not incl_core.get():
                    continue
                if not (rel or core or abb):
                    continue
                check = rel or (core and incl_core.get())
                rid = tv.insert("", "end", values=("☑" if check else "☐",
                                                   p["name"] or p["code"],
                                                   inst_pver(p, self.by_code) or p["version"],
                                                   p["publisher"]))
                marked[rid] = check
                rows_by_id[rid] = p

        def click(event):
            if tv.identify_column(event.x) != "#1":
                return
            rid = tv.identify_row(event.y)
            if rid:
                marked[rid] = not marked[rid]
                tv.set(rid, "chk", "☑" if marked[rid] else "☐")
        tv.bind("<Button-1>", click)
        fill()

        def go():
            ops = []
            chosen = [rows_by_id[r] for r, m in marked.items() if m]
            def rank(p):
                it = self.by_code.get(p["code"])
                cat = it.cat if it else name_category(p["name"], device_label(p["name"]))
                return (-CAT_RANK.get(cat, 3), vkey(inst_pver(p, self.by_code)))
            for p in sorted(chosen, key=rank, reverse=True):
                ops.append(Op("uninstall", code=p["code"], name=p["name"],
                              ver=inst_pver(p, self.by_code) or p["version"], why="полная очистка"))
            if not ops:
                messagebox.showinfo("Очистка", "Нечего удалять.", parent=dlg)
                return
            if not messagebox.askyesno("Подтверждение",
                                       "Будет УДАЛЕНО пакетов: %d.\nПродолжить?" % len(ops), parent=dlg):
                return
            dlg.destroy()
            self.start_ops(ops, verify=False)

        bf = ttk.Frame(dlg, padding=6)
        ttk.Button(bf, text="Удалить отмеченные", command=go).pack(side="right")
        ttk.Button(bf, text="Отмена", command=dlg.destroy).pack(side="right", padx=6)
        bf.pack(fill="x", side="bottom")
        tv.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)
        vsb.pack(side="left", fill="y", pady=6)

    def show_plan(self):
        if not self.items:
            messagebox.showinfo("План", "Сначала выполните сканирование.")
            return
        allowed = self.type_cats()
        selected = [it for it in self.items if it.path in self.checked and it.cat in allowed]
        if not selected:
            messagebox.showinfo("План", "Не отмечено ни одного пакета.")
            return
        cp_newest = self.opt_cp_newest.get()
        ops = build_plan(selected, self.installed, self.by_code, cp_newest)
        exe_items = [it for it in selected if it.exe and self.opt_exe.get()]
        for it in exe_items:
            ops.append(Op("install", src=it.path, code="", name=it.name, ver=it.pver or it.ver,
                          why="EXE с ключами: " + self.exe_args.get(), item=it))
        if not ops:
            messagebox.showinfo("План", "Все отмеченные пакеты уже установлены. Работа не требуется.")
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("План операций (%d)" % len(ops))
        dlg.geometry("1060x640")
        dlg.minsize(820, 460)
        dlg.transient(self.root); dlg.grab_set()
        cols = ("n", "act", "name", "ver", "why")
        tv = ttk.Treeview(dlg, columns=cols)
        tv.heading("#0", text=""); tv.column("#0", width=0, stretch=False)
        for c, t, w in (("n", "№", 46), ("act", "Действие", 110), ("name", "Пакет", 420),
                        ("ver", "Версия пакета", 110), ("why", "Основание", 320)):
            tv.heading(c, text=t); tv.column(c, width=w, anchor="w")
        vsb = ttk.Scrollbar(dlg, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=vsb.set)
        for i, op in enumerate(ops, 1):
            act = {"install": "УСТАНОВКА", "uninstall": "УДАЛЕНИЕ", "note": "ВНИМАНИЕ"}[op.action]
            tv.insert("", "end", values=(i, act, op.name, op.ver, op.why))

        def go():
            dlg.destroy()
            self.start_ops(ops, verify=True)

        bf = ttk.Frame(dlg, padding=6)
        ttk.Label(bf, text="Установок: %d, удалений: %d   |   Тип: %s   |   CP: %s" %
                  (sum(1 for o in ops if o.action == "install"),
                   sum(1 for o in ops if o.action == "uninstall"),
                   self.cat_type.get(),
                   "только новейшая" if cp_newest else "все версии")).pack(side="left")
        ttk.Button(bf, text="Закрыть", command=dlg.destroy).pack(side="right", padx=6)
        ttk.Button(bf, text="НАЧАТЬ", command=go).pack(side="right")
        bf.pack(fill="x", side="bottom")
        tv.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)
        vsb.pack(side="left", fill="y", pady=6)

    def start_ops(self, ops, verify):
        if not is_admin():
            messagebox.showerror("Права", "Запустите программу от имени администратора.")
            return
        self.running = True
        self.cancel.clear()
        self.btn_cancel.configure(state="normal")
        for b in (self.btn_scan, self.btn_plan, self.btn_del_sel, self.btn_cleanup):
            b.configure(state="disabled")
        self.nb.select(self.tab_log)
        ex = Executor(self, ops, verify)
        self.progress.configure(value=0, maximum=len(ops))
        def work():
            try:
                ex.run()
            except Exception as e:
                self.q.put(("log", "КРИТИЧЕСКАЯ ОШИБКА: %r" % e))
                self.q.put(("finished", {"reboot": False, "problems": [repr(e)], "cancelled": True}))
        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                if kind == "log":
                    self.jlog(data)
                elif kind == "prog":
                    done, total, text = data
                    self.progress.configure(maximum=max(total, 1), value=done)
                    self.status.configure(text=text[:90])
                elif kind == "scan_done":
                    self.items, self.by_code, self.installed = data
                    self.fill_catalog()
                    self.fill_installed()
                    self.btn_scan.configure(state="normal")
                elif kind == "inst_done":
                    self.installed = data
                    self.fill_installed()
                    if self.items:
                        inst_codes = {p["code"] for p in self.installed}
                        for lid, it in self.leaf.items():
                            if it.exe or it.dup or it.err:
                                continue
                            cur = self.tree.set(lid, "state")
                            if cur.startswith("ОШИБКА"):
                                continue
                            self.tree.set(lid, "state",
                                          "установлен" if it.code in inst_codes else "отсутствует")
                elif kind == "inst_refresh":
                    self.refresh_installed_async()
                elif kind == "state":
                    path, s = data
                    lid = self.leaf_id.get(path)
                    if lid:
                        self.tree.set(lid, "state", s)
                elif kind == "finished":
                    self.running = False
                    self.btn_cancel.configure(state="disabled")
                    for b in (self.btn_scan, self.btn_plan, self.btn_del_sel, self.btn_cleanup):
                        b.configure(state="normal")
                    self.status.configure(text="Завершено")
                    msg = "Операции завершены."
                    if data["cancelled"]:
                        msg = "Операции прерваны."
                    if data["problems"]:
                        msg += "\n\nПроблемы:\n" + "\n".join(data["problems"][:15])
                    if data["reboot"]:
                        msg += "\n\nТребуется перезагрузка компьютера."
                    messagebox.showinfo("Итог", msg)
                    if self.exit_requested:
                        self.save_settings()
                        self.root.destroy()
                        return
        except queue.Empty:
            pass
        if not self.exit_requested or self.running:
            self.root.after(100, self.poll)
        else:
            self.root.destroy()

# --- поддержка EXE в исполнителе -------------------------------------------
_orig_msiexec = Executor.msiexec
def _msiexec_with_exe(self, args, tag):
    if len(args) == 2 and args[0] == "/i" and args[1].lower().endswith(".exe"):
        self.seq += 1
        extra = self.app.exe_args.get().strip()
        import shlex
        try:
            extra_args = shlex.split(extra, posix=False)
        except ValueError:
            extra_args = extra.split()
        extra_args = [a[1:-1] if a.startswith('"') and a.endswith('"') else a for a in extra_args]
        full = [args[1]] + extra_args
        self.log(">>> EXE: " + " ".join('"%s"' % a if " " in a else a for a in full))
        rc = subprocess.run(full, creationflags=CREATE_NO_WINDOW).returncode
        self.log("EXE rc=%s: %s" % (rc, tag))
        return rc
    return _orig_msiexec(self, args, tag)
Executor.msiexec = _msiexec_with_exe

if __name__ == "__main__":
    if os.name != "nt":
        print("Только для Windows")
        sys.exit(1)
    root = tk.Tk()
    st = ttk.Style()
    try:
        st.theme_use("vista")
    except tk.TclError:
        pass
    st.configure("Treeview", rowheight=26, font=("Segoe UI", 12))
    app = App(root)
    root.mainloop()