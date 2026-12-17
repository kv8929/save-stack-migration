"""Offline ASA migration. Reject unverified formats and publish new files only."""
import hashlib
import json
import math
import os
import runpy
import shutil
import sqlite3
import struct
import sys
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import closing
from itertools import zip_longest
from pathlib import Path

try:
    R = runpy.run_path(str(Path(__file__).with_name("save_items.py")))
except Exception:
    sys.exit("SAVE_REWRITE_FAILED cannot load the companion save_items.py")
BP = "BlueprintGeneratedClass "
U32 = struct.Struct("<I")
ZERO = b"\0"*4
LIMIT = 10000


class Stop(Exception):
    """Only static diagnostics are safe for output."""


class NotNeeded(Exception):
    """Validated input with no eligible class edits."""


def unsupported(report, reasons):
    if reasons:
        report["unsupported"] = [{"kind":label,"count":count} for label,count in sorted(reasons.items())]
        raise Stop("unsupported " + ", ".join(f"{label}={n}" for label,n in sorted(reasons.items())))


def check(ok, reason):
    if not ok:
        raise Stop(reason)


def u(b, p=0):
    return U32.unpack_from(b, p)[0]


def short(path):
    return path.rsplit(".", 1)[1]


FUEL_FIELDS = ("FuelItemTrueClass","ReplicatedFuelItemClass")
CATEGORIES = ("storage", "crop", "cooler", "cooker", "recipe", "transport",
              "physical", "sorting", "supply_filter", "fuel", "fuel_replica")


def source_rules(config):
    """Only the listed classes may use each of these typed properties."""
    allowed = config.get("sources", {})
    scalar, arrays = {}, {}
    for role,field in (("storage","SelectedResourceClass"), ("crop","PlantedCrop"),
                       ("cooker","AutoCraftItemClass")):
        for src in allowed.get(role,[]):
            scalar[src,field] = role
    for src in allowed.get("fuel",[]):
        scalar[src,FUEL_FIELDS[0]] = "fuel"
        scalar[src,FUEL_FIELDS[1]] = "fuel_replica"
    for role,field in (("cooler","resourceNeeded"), ("supply_filter","resourceNeeded"),
                       ("sorting","SortingInputs")):
        for src in allowed.get(role,[]):
            check((src,field) not in arrays, "overlapping array roles")
            arrays[src,field] = role
    return allowed,scalar,arrays


RECIPE_TYPE = ["ArrayProperty", "StructProperty", "CraftingResourceRequirement", "/Script/ShooterGame"]


def crc_table():
    table = []
    for i in range(256):
        x = i << 24
        for _ in range(8):
            x = ((x << 1) ^ ((x >> 31) * 0x04C11DB7)) & 0xffffffff
        table.append(x)
    return table


CRC = crc_table()


def name_key(text):
    check(text.isascii() and "\0" not in text, "unsupported name encoding")
    key = 0
    for byte in text.upper().encode("utf-16le"):
        key = (key >> 8) ^ CRC[(key ^ byte) & 255]
    return key


def get_header(db):
    return db.execute("SELECT value FROM custom WHERE key='SaveHeader'").fetchone()[0]


def extend_header(header, names, added):
    start = u(header, 10)
    result = bytearray(header)
    U32.pack_into(result, start, len(names) + len(added))
    for key, text in sorted(added.items(), key=lambda pair: pair[1]):
        encoded = text.encode("ascii") + b"\0"
        result.extend(struct.pack("<Ii", key, len(encoded)))
        result.extend(encoded)
    parsed, offset = R["dictionary"](result)
    check(start == offset and parsed == names | added and
          list(parsed)[:len(names)] == list(names), "name table round trip failed")
    return bytes(result)


def sites(b, legacy):
    # Locate candidates, then require a typed parse at precisely the same byte.
    start = 0
    while True:
        pos = b.find(b"\x01\x00", start)
        if pos < 0 or pos+10 > len(b):
            return
        if u(b,pos+2) in legacy and u(b,pos+6) == 0:
            yield pos
        start = pos+1


def old_token_check(db, audit, expected, report):
    # Opaque data or an accidental match can veto a migration, never cause an edit.
    needles = {k:U32.pack(k) for k in audit.old}
    totals = Counter()
    custom_hits = 0
    for label, buf in db.execute("SELECT key,value FROM custom"):
        data = buf[:audit.table_start] if label == "SaveHeader" else buf
        custom_hits += sum(data.count(tok) for tok in needles.values())
    for block in R["iter_batches"](db.execute("SELECT value FROM game")):
        data = b"".join(block)
        for k, token in needles.items():
            if token in data:
                totals[k] += sum(row.count(token) for row in block)
    unsupported(report, +Counter(custom_tokens=custom_hits, game_tokens=sum((totals-expected).values()),
                                 missing_tokens=sum((expected-totals).values())))


def properties(b,names):
    return list(R["tags"](b,R["prop_start"](b),len(b),names))


def one(fields, name, optional=False):
    found = [item for item in fields if item[0] == name]
    check(len(found) == 1 or (optional and not found), "missing or duplicate property")
    return found[0] if found else None


def count_field(b, fields, name):
    field = one(fields, name, True)
    if not field:
        return None
    _, types, p, size, fl = field
    check(types == ["IntProperty"] and size == 4 and fl == 0 and u(b,p) < 2**31, "invalid count")
    return u(b,p)


def flag(fields, name):
    field = one(fields, name, True)
    if not field:
        return False
    check(field[1] == ["BoolProperty"] and field[3] == 0 and field[4] in (0,16), "invalid item flag")
    return bool(field[4] & 16)


def ingredients(b, fields, names):
    _, types, p, size, flags = one(fields, "CustomResourceRequirements")
    check(types == RECIPE_TYPE and flags == 0, "unrecognized recipe array type")
    end = p+size
    count = u(b,p)
    check(0 < count <= size//8, "unexpected recipe length")
    p += 4
    rows = {}
    for _ in range(count):
        entries = list(R["tags"](b,p,end,names))
        check([(k,t,n,f) for k,t,_,n,f in entries] == [
            ("BaseResourceRequirement", ["FloatProperty"], 4, 0),
            ("ResourceItemType", ["ObjectProperty"], 10, 0),
            ("bCraftingRequireExactResourceType", ["BoolProperty"], 0, 16)],
              "unrecognized ingredient layout")
        amount = struct.unpack_from("<f", b, entries[0][2])[0]
        check(math.isfinite(amount) and amount > 0, "invalid ingredient quantity")
        site = entries[1][2]
        text = names[u(b,site+2)]
        check(b[site:site+2] == b"\x01\x00" and u(b,site+6) == 0 and text.startswith(BP)
              and R["path_ok"](text[len(BP):]), "unexpected ingredient reference")
        rows[site] = text[len(BP):], amount
        p = entries[-1][2]
        check(names[u(b,p)] == "None" and u(b,p+4) == 0, "missing ingredient boundary")
        p += 8
    check(p == end, "trailing recipe data")
    return rows


class Plan:
    def __init__(self, audit, mapping, report):
        self.audit = audit
        self.names = audit.names
        self.legacy = audit.old
        self.mapping = {r["old"]:r["new"] for r in mapping["entries"]}
        self.transport = R["RULES"]["transport"]
        self.assets = self.mapping | self.transport
        self.allowed,self.scalar,self.arrays = source_rules(mapping)
        self.added = {}
        self.changes = {}
        self.protected = set()
        self.seen = Counter()
        self.by_item = {}
        self.skip = Counter()
        self.oversize = Counter()
        self.counts = dict.fromkeys(CATEGORIES, 0)
        self.report = report
        self.recipes = {}
        self.held = Counter()
        report["edits"] = self.counts
        for key, text in self.names.items():
            check(name_key(text) == key, "name token does not match verified algorithm")

    def change(self, key, b, offset, old, new, kind, amount=None, units=None):
        before = u(b, offset)
        prefix = "" if offset == 0 else BP
        check(self.names[before] == prefix+old and u(b,offset+4) == 0, "unexpected source reference")
        label = prefix + new
        after = name_key(label)
        if after not in self.names:
            check(self.added.setdefault(after,label) == label, "new name collision")
        else:
            check(self.names[after] == label, "existing name collision")
        patches = self.changes.setdefault(key,{})
        check(offset not in patches and before != after, "overlapping or ineffective edit")
        patches[offset] = before,after
        self.counts[kind] += 1
        entry = self.by_item.setdefault((kind,old), dict(kind=kind, old=old, new=new, references=0))
        entry["references"] += 1
        if kind == "storage" or not prefix:
            entry["quantity"] = entry.get("quantity",0) + (amount or 0)
            entry["missing_count"] = entry.get("missing_count",0) + int(amount is None)
        if not prefix:
            entry.setdefault("stack_quantities",[]).append(amount)
            if amount > LIMIT:
                self.oversize[(old,amount)] += 1
        if units is not None:
            entry["recipe_units"] = entry.get("recipe_units",0) + units

    def owner(self, key):
        owner = self.audit.owners[key]
        check(owner and owner in self.audit.all_objects and self.audit.inverse.get(key) == owner,
              "cannot verify both directions of an inventory link")
        return owner

    def record(self, key, b):
        token = u(b)
        pending = set(sites(b,self.legacy))
        if token not in self.legacy and not pending:
            return
        src = self.names[token]
        fields = properties(b,self.names)
        is_item = key in self.audit.owners
        eng = flag(fields,"bIsEngram")
        bp = flag(fields,"bIsBlueprint")
        if token in self.legacy:
            self.seen[token] += 1
            check(is_item and src == self.legacy[token], "unexpected legacy object class")
            if eng or bp:
                check(not pending, "unclassified internal reference in a protected item")
                self.protected.add(key)
                self.skip[("engram" if eng else "blueprint",short(src))] += 1
                return
            check(src in self.assets and not pending, "unmapped or nested legacy physical item")
            amount = count_field(b,fields,"ItemQuantity")
            if amount is None:
                amount = 1
            check(amount > 0, "invalid item stack")
            self.owner(key)
            kind = "transport" if src in self.transport else "physical"
            self.change(key,b,0,src,self.assets[src],kind,amount)
            return

        # Stock custom-recipe blueprints are separate from legacy-class blueprints.
        check(not eng and (not bp or src in self.allowed.get("recipe",[])), "unexpected protected reference")
        if src in self.allowed.get("fuel",[]):
            pair = [one(fields,n) for n in FUEL_FIELDS]
            check(all(t == ["ObjectProperty"] and l == 10 and not z and p in pending
                      for _,t,p,l,z in pair) and u(b,pair[0][2]+2) == u(b,pair[1][2]+2),
                  "inconsistent active and replicated fuel classes")
        for name,types,p,size,flags in fields:
            hits = {s for s in pending if p <= s and s+10 <= p+size}
            if not hits:
                continue
            one(fields,name)
            check(flags == 0, "unsupported tag flags")
            amounts = {}
            if types == ["ObjectProperty"] and size == 10 and hits == {p}:
                if is_item and not bp and name == "ItemCustomClass":
                    self.skip[("ItemCustomClass",short(src))] += 1
                    self.protected.add(key)
                    self.held[short(src)] += 1
                    self.seen[u(b,p+2)] += 1
                    pending.remove(p)
                    continue
                kind = self.scalar.get((src,name))
                check(kind and not is_item, "unrecognized scalar reference")
            elif (src,name) in self.arrays and not is_item and types == ["ArrayProperty","ObjectProperty"]:
                valid = {q for code,q in R["object_array"](b,p,size) if code == 1}
                check(hits <= valid, "unrecognized supply array slot")
                kind = self.arrays[src,name]
            elif src in self.allowed.get("recipe",[]) and is_item and name == "CustomResourceRequirements":
                rows = ingredients(b,fields,self.names)
                check(hits <= rows.keys(), "unexpected ingredient position")
                amounts = {q:v[1] for q,v in rows.items()}
                self.recipes[key] = (src, bp, self.owner(key),
                                     [(self.mapping.get(a,a), n) for a,n in rows.values()])
                kind = "recipe"
            else:
                raise Stop("unclassified reference or property layout")
            for site in sorted(hits):
                token = u(b,site+2)
                self.seen[token] += 1
                old = self.legacy[token]
                allowed = self.assets if kind == "storage" else self.mapping
                check(old in allowed, "missing remap for a referenced class")
                new = allowed[old]
                if kind == "crop":
                    check(short(new).startswith("PrimalItemConsumable_Seed_"), "unexpected seed target")
                # Supply/sort filters on these exact classes can contain any
                # item in the verified remap, including non-food assignments.
                if kind in ("fuel","fuel_replica"):
                    check(short(new) in ("PrimalItemResource_Thatch_C","PrimalItemResource_Wood_C",
                                         "PrimalItemResource_FungalWood_C"), "unverified fuel class")
                if kind == "cooker":
                    check(short(new) == "PrimalItemConsumable_SweetVeggieCake_C", "unverified cooker target")
                qty = count_field(b,fields,"ResourceCount") if kind == "storage" else None
                self.change(key,b,site+2,old,new,kind,qty,amounts.get(site))
            pending.difference_update(hits)
        check(not pending, "unclassified reference outside supported properties")
        check(key not in self.protected or key not in self.changes, "protected item would be changed")

    def finish(self, db, original):
        refs = original["references"]
        check(sum(self.seen.values()) == refs["class_rows"] + refs["non_item"]["occurrences"]
              + refs["inside_item"]["occurrences"], "audit and typed reference counts disagree")
        old_token_check(db,self.audit,self.seen,self.report)
        self.report["original_tokens_accounted_for"] = sum(self.seen.values())
        self.report["game_rows_changed"] = len(self.changes)
        self.report["name_table"] = dict(original=len(self.names), appended=len(self.added),
                                         final=len(self.names)+len(self.added), original_keys_verified=True)
        self.report["per_item"] = [self.by_item[k] for k in sorted(self.by_item)]
        self.report["oversize_threshold"] = LIMIT
        self.report["oversize_transport"] = [dict(class_path=k,quantity=n,stacks=cnt)
                                             for (k,n),cnt in sorted(self.oversize.items()) if k in self.transport]
        self.report["oversize_mapped_items"] = [dict(class_path=self.mapping[k],quantity=n,stacks=cnt)
                                                for (k,n),cnt in sorted(self.oversize.items()) if k in self.mapping]
        reasons = {"engram":"preserve whole legacy engram", "blueprint":"preserve whole legacy blueprint",
                   "ItemCustomClass":"association with additional item state is not verified"}
        self.report["skipped"] = [dict(category=k, source_class=src, count=c, reason=reasons[k])
                                  for (k,src),c in sorted(self.skip.items())]
        self.report["skipped_counts"] = {t:sum(v for (k,_),v in self.skip.items() if k == t) for t in reasons}
        if self.audit.slot_refs:
            self.report["skipped_counts"]["player_slot_defaults"] = sum(self.audit.slot_refs.values())
            self.report["skipped"].append(dict(category="player_slot_defaults",
                source_class="PlayerState_DefaultItemSlotClasses",count=sum(self.audit.slot_refs.values()),
                reason="protected player settings; not stored items or structure class pointers"))
        self.header = extend_header(get_header(db), self.names, self.added)

    def patch(self, key, blob):
        out = bytearray(blob)
        end = 0
        for p,(old,new) in sorted(self.changes[key].items()):
            check(p >= end and u(blob,p) == old, "source reference changed")
            U32.pack_into(out,p,new)
            end = p+4
        return bytes(out)


def audit_summary(a):
    out = {}
    for key in ("totals","legacy","travel"):
        row = a[key]
        section = {k:row[k] for k in ("storage_records","storage_quantity","storage_missing_count",
                                        "combined_quantity")}
        for kind in R["KINDS"]:
            section[kind] = {f:row[kind][f] for f in ("stacks","quantity","classes")}
        out[key] = section
    refs = a["references"]
    for key in ("non_item","inside_item"):
        out[key] = {k:refs[key][k] for k in ("occurrences","records")}
        out[key]["sources"] = [dict(class_name=row["class_name"], occurrences=row["occurrences"],
                                    properties=dict(row["properties"])) for row in refs[key]["sources"]]
    out["name_table"] = refs["name_table"]
    if "player_slot_defaults" in refs:
        out["player_slot_defaults"] = refs["player_slot_defaults"]
    out["game_rows"] = a["stats"]["game_rows"]
    return out


def rollup(summary, storage_map, physical_map):
    """Normalize only the categories explicitly authorized to move."""
    totals = Counter()
    for row in summary["items"]:
        name = row["class_path"]
        totals[name,"both"] += row["both_flags"]
        for kind in R["KINDS"]:
            dest = physical_map.get(name,name) if kind == "physical" else name
            for field, count in row[kind].items():
                totals[dest,kind,field] += count
    for row in summary["storage"]:
        dest = storage_map.get(row["class_path"],row["class_path"])
        for field in ("records","quantity","missing_count"):
            totals[dest,"storage",field] += row[field]
        for source, n in row["sources"].items():
            totals[dest,"storage_source",source] += n
    return totals


def compare_counts(plan, before, after):
    a = rollup(before,plan.assets,plan.assets)
    b = rollup(after,{}, {})
    check(a == b, "class or quantity mismatch after migration")
    old = after["legacy"]
    check(not old["storage_records"] and not old["physical"]["stacks"], "legacy inventory left")
    check(plan.counts["storage"] == before["legacy"]["storage_records"], "unverified storage count")
    refs = after["references"]
    check(refs.get("player_slot_defaults") == before["references"].get("player_slot_defaults"),
          "protected player slot data changed")
    check(not refs["non_item"]["occurrences"] and
          refs["class_rows"] == old["engram"]["stacks"] + old["blueprint"]["stacks"],
          "unexpected residual references")
    held = {s["class_name"]:s["properties"] for s in refs["inside_item"]["sources"]}
    check(held == {k:{"ItemCustomClass":v} for k,v in plan.held.items()},
          "unintended remaining item references")
    check(all(after["stats"][k] == before["stats"][k] for k in before["stats"]
              if k not in ("name_entries","legacy_class_rows","matching_item_class_prefixes")),
          "unexpected change in audit diagnostics")
    delta = {}
    def item(summary, paths):
        rows = [r["physical"] for r in summary["items"] if r["class_path"] in paths]
        return {k:sum(r[k] for r in rows) for k in ("stacks","quantity")}
    for stock in sorted(set(plan.transport.values())):
        carriers = {src for src,dst in plan.transport.items() if dst == stock}
        delta[stock] = {"stock_before":item(before,{stock}), "transfer_before":item(before,carriers),
                        "stock_after":item(after,{stock})}
    lines = []
    initial = {r["class_path"]:r for r in before["storage"]}
    final = {r["class_path"]:r for r in after["storage"]}
    for stock in sorted({r["new"] for r in plan.by_item.values() if r["kind"] == "storage"}):
        base = initial.get(stock,{}).get("quantity",0)
        lines.append(dict(stock=stock, before=base, after=final[stock]["quantity"],
                          moved=final[stock]["quantity"]-base))
    moved = sum(r["moved"] for r in lines)
    check(moved == before["legacy"]["storage_quantity"], "incorrect storage credit")
    plan.report.update(transport=delta, stock_storage_delta=lines, storage_moved=moved,
                       all_classes_and_quantities_match=True, after=audit_summary(after))


def value_for(db,key):
    return db.execute("SELECT value FROM game WHERE key=?",(key,)).fetchone()[0]


def recipe_check(db, plan, audit):
    counts = Counter()
    blueprint_bags = defaultdict(set)
    formula = []
    for key,(src,bp,bag,expected) in plan.recipes.items():
        b = value_for(db,key)
        fields = properties(b,audit.names)
        got = list(ingredients(b,fields,audit.names).values())
        check(audit.names[u(b)] == src and flag(fields,"bIsBlueprint") == bp and
              not flag(fields,"bIsEngram") and expected == got and
              all(s.startswith("/Game/") for s,_ in got), "recipe readback mismatch")
        check(audit.owners.get(key) == audit.inverse.get(key) == bag, "recipe inventory changed")
        role = "blueprint" if bp else "physical"
        counts[role+"_items"] += 1
        counts[role+"_ingredients"] += len(got)
        if bp:
            blueprint_bags[bag].add(key)
            formula.append(dict(recipe=short(src), exact=True,
                                materials=[dict(stock=s,required=n) for s,n in got]))
    stations = Counter()
    for key,token in audit.all_objects.items():
        if blueprint_bags and audit.names.get(token) in plan.allowed.get("cooker",[]):
            b = value_for(db,key)
            fld = one(properties(b,audit.names),"MyInventoryComponent",True)
            if fld and fld[1] == ["ObjectProperty"] and fld[3] == 18 and b[fld[2]:fld[2]+2] == b"\0\0":
                stations[b[fld[2]+2:fld[2]+18]] += 1
    links = []
    for bag,expected in blueprint_bags.items():
        b = value_for(db,bag)
        _,types,p,n,flags = one(properties(b,audit.names),"InventoryItems")
        check(types == ["ArrayProperty","ObjectProperty"] and flags == 0, "unverified recipe inventory")
        entries = Counter(b[q+2:q+18] for kind,q in R["object_array"](b,p,n) if kind == 0)
        check(all(entries[k] == 1 for k in expected), "recipe missing or duplicated in inventory")
        bag_name = short(audit.names[u(b)])
        if bag_name == "PrimalInventoryBP_CookingPot_Industrial_C":
            check(stations[bag] == 1, "cannot establish unique cooking station")
        links.append(dict(inventory_class=bag_name, recipes=len(expected),
                          inventory_entries=u(b,p), cooking_station_links=stations[bag]))
    plan.report["recipes_verified"] = dict(counts=counts, blueprint_inventories=links,
                                            formulas=formula, quantities_and_exact_flags_preserved=True)


def compare_rows(db, other, plan):
    tables = {}
    for table in ("game","custom"):
        statement = "SELECT key,value FROM " + table + " ORDER BY key"
        total = changed = kept = 0
        hashes = [hashlib.sha256(),hashlib.sha256()]
        for first,second in zip_longest(db.execute(statement),other.execute(statement)):
            check(first and second and first[0] == second[0], "row or key mismatch")
            key, raw = first
            out = second[1]
            total += 1
            if table == "game" and key in plan.changes:
                # Re-check the untouched intervals and the target of each edit independently.
                check(len(raw) == len(out) and key not in plan.protected, "changed protected record")
                start = 0
                for p,(old,new) in sorted(plan.changes[key].items()):
                    check(raw[start:p] == out[start:p] and u(raw,p) == old and u(out,p) == new,
                          "unapproved offset or incorrect target")
                    start = p+4
                check(raw[start:] == out[start:], "unexpected trailing change")
                changed += 1
            elif table == "custom" and key == "SaveHeader" and plan.added:
                check(out == plan.header, "unexpected SaveHeader edit")
                changed += 1
            else:
                check(raw == out, "untouched row differs")
                if table == "game" and key in plan.protected:
                    kept += 1
                for hasher,(k,v) in zip(hashes,(first,second)):
                    packed = k if isinstance(k,bytes) else k.encode("utf8")
                    hasher.update(struct.pack("<QQ",len(packed),len(v)))
                    hasher.update(packed)
                    hasher.update(v)
        check(changed == (len(plan.changes) if table == "game" else int(bool(plan.added))) and
              hashes[0].digest() == hashes[1].digest(), "changed row count or unchanged-row hash mismatch")
        if table == "game":
            check(kept == len(plan.protected), "missing protected records")
        tables[table] = dict(rows=total, changed=changed, unchanged=total-changed, keys_equal=True,
                             unchanged_bytes_equal=True, unchanged_sha256_equal=True, protected_equal=kept)
    plan.report["row_checks"] = tables


def clean_sidecars(path):
    check(not any(os.path.lexists(str(path)+s) for s in ("-wal","-journal","-shm")),
          "use standalone offline files without SQLite sidecars")


def fingerprint(path):
    st = path.stat()
    with path.open("rb") as handle:
        sha = hashlib.file_digest(handle,"sha256").digest()
    return st.st_size, st.st_mtime_ns, sha


def connect(path, writable=False):
    uri = path.as_uri() + ("?mode=rw" if writable else "?mode=ro&immutable=1")
    db = sqlite3.connect(uri,uri=True)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        if not writable:
            db.execute("PRAGMA query_only=ON")
        check(db.execute("PRAGMA journal_mode").fetchone() == ("delete",), "unexpected journal mode")
        schema = set(db.execute("SELECT name,type FROM sqlite_master"))
        check(schema == {("game","table"),("custom","table"),("sqlite_autoindex_game_1","index"),
                         ("sqlite_autoindex_custom_1","index")}, "unexpected SQLite schema")
        for table,t in [("game","BLOB"),("custom","VARCHAR(64)")]:
            check([r[1:3] for r in db.execute("PRAGMA table_info("+table+")")] ==
                  [("key",t),("value","BLOB")], "unexpected table columns")
        check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity check failed")
        return db
    except BaseException:
        db.close()
        raise


def write_copy(source, temp, plan, signature):
    with source.open("rb") as src, temp.open("xb") as dst:
        shutil.copyfileobj(src,dst,1024*1024)
    check(fingerprint(temp)[2] == signature[2], "copy differs from original")
    with closing(connect(temp,True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for key in plan.changes:
            new = plan.patch(key,value_for(db,key))
            check(db.execute("UPDATE game SET value=? WHERE key=?",(new,key)).rowcount == 1,
                  "game row update failed")
        if plan.added:
            check(db.execute("UPDATE custom SET value=? WHERE key='SaveHeader'",(plan.header,)).rowcount == 1,
                  "name table update failed")
    clean_sidecars(temp)


def migrate(source, temp, mapping, report):
    report["stage"] = "source"
    clean_sidecars(source)
    signature = fingerprint(source)
    with closing(connect(source)) as db:
        report["stage"] = "original_audit"
        audit = R["Audit"](db)
        before = audit.run()
        stats = before["stats"]
        problems = Counter({k:stats[k] for k in ("unclassified_object_matches","inline_legacy_hints",
                            "legacy_non_item_class_rows","duplicate_inverse_links","storage_inventory_overlap",
                            "storage_bag_duplicate","storage_bag_missing") if stats[k]})
        if stats["custom_legacy_hints"] != stats.get("classified_slot_blobs",0):
            problems["custom_inline_blobs"] = stats["custom_legacy_hints"] - stats.get("classified_slot_blobs",0)
        unsupported(report,problems)
        report["stage"] = "plan"
        plan = Plan(audit,mapping,report)
        for key,b in db.execute("SELECT key,value FROM game"):
            try:
                plan.record(key,b)
            except Stop as exc:
                # Count all blocked records before failing. Only technical
                # property identifiers and static diagnostics may leave here.
                hits = set(sites(b,audit.old))
                if not hits:
                    problems[str(exc)] += 1
                    continue
                for name,ts,p,n,_ in properties(b,plan.names):
                    found = {q for q in hits if p <= q and q+10 <= p+n}
                    if found:
                        field = name if R["PROP"].fullmatch(name) and not any(c.isdigit() for c in name) else "property"
                        problems[f"{exc} ({field})"] += len(found)
                        hits -= found
                if hits:
                    problems["outside supported properties"] += len(hits)
        unsupported(report,problems)
        report["stage"] = "reference_coverage"
        plan.finish(db,before)
        report["before"] = audit_summary(before)
        if not plan.changes:
            clean_sidecars(source)
            check(fingerprint(source) == signature, "original changed while being processed")
            raise NotNeeded
        report["stage"] = "copy_and_update"
        write_copy(source,temp,plan,signature)
        report["stage"] = "reopen"
        with closing(connect(temp)) as other:
            report["integrity_check"] = "ok"
            report["stage"] = "byte_comparison"
            compare_rows(db,other,plan)
            report["stage"] = "output_audit"
            output = R["Audit"](other)
            after = output.run()
            check(output.names == plan.names | plan.added, "output name table differs")
            compare_counts(plan,before,after)
            report["stage"] = "recipe_links"
            recipe_check(other,plan,output)
    clean_sidecars(source)
    check(fingerprint(source) == signature, "original changed while being processed")
    report["input_hash_size_and_mtime_unchanged"] = True


def emit(path, data):
    with path.open("x",encoding="utf8",newline="\n") as out:
        json.dump(data,out,ensure_ascii=True,allow_nan=False,indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())


def publish(temp, target):
    # Never replace a file created after preflight.
    if os.name == "nt":
        os.rename(temp,target)
    else:
        os.link(temp,target)


def main(args):
    parser = R["Command"](description="Rewrite supported references in a new offline copy. Never edits the input.",
                          epilog="Exit 0: written. Exit 3: no applicable edits, no files. Exit 1: error.")
    parser.add_argument("save",help="Source .ark from a stopped server")
    parser.add_argument("output",help="New .ark save")
    parser.add_argument("report",help="New .json verification report")
    parser.add_argument("--map",dest="mapping",required=True,help="Verified mapping JSON")
    opts = parser.parse_args(args)
    start = time.perf_counter()
    report = dict(format="asa-reference-rewrite-v1",status="failed",stage="paths")
    receipt = None
    save_written = False
    try:
        original,destination,mapping_path,out_json = map(Path,(opts.save,opts.output,opts.mapping,opts.report))
        check(original.suffix.lower() == destination.suffix.lower() == ".ark" and
              mapping_path.suffix.lower() == out_json.suffix.lower() == ".json", "unexpected file extension")
        source = original.resolve(strict=True)
        mapping_path = mapping_path.resolve(strict=True)
        check(source.is_file() and mapping_path.is_file(), "regular input files required")
        check(not os.path.lexists(out_json) and out_json.parent.is_dir(), "choose a new report file")
        receipt = out_json
        check(not os.path.lexists(destination) and destination.parent.is_dir(), "choose a new output save")
        clean_sidecars(destination)
        report["stage"] = "mapping"
        mapping = R["load_rules"](mapping_path)
        report["mapping_count"] = len(mapping["entries"])+len(mapping.get("transport",[]))
        # Private, same-volume staging. Publish only after closing SQLite and all checks.
        with tempfile.TemporaryDirectory(dir=destination.parent.resolve()) as folder, \
             tempfile.TemporaryDirectory(dir=receipt.parent.resolve()) as report_folder:
            temp = Path(folder)/"checked.ark"
            draft = Path(report_folder)/"checked.json"
            migrate(source,temp,mapping,report)
            report["stage"] = "prepare_report"
            report["seconds"] = round(time.perf_counter()-start,3)
            emit(draft,dict(report,stage="complete",status="ok"))
            report["stage"] = "publish"
            clean_sidecars(destination)
            check(not os.path.lexists(receipt), "report already exists")
            publish(temp,destination)
            save_written = True
            report["stage"] = "publish_report"
            publish(draft,receipt)
        print("SAVE_REWRITE_OK rows=%d edits=%d storage=%d seconds=%.3f" % (
            report["game_rows_changed"],sum(report["edits"].values()),report["storage_moved"],report["seconds"]))
        return 0
    except NotNeeded:
        kept = report["skipped_counts"]
        print("SAVE_REWRITE_NOT_NEEDED edits=0 names=%d engrams=%d blueprints=%d item_custom=%d slots=%d save_written=False" %
              (report["before"]["name_table"]["legacy_names"],kept["engram"],kept["blueprint"],
               kept["ItemCustomClass"],kept.get("player_slot_defaults",0)))
        return 3
    except Exception as exc:
        reason = str(exc) if isinstance(exc,(Stop,R["FormatError"])) else type(exc).__name__
        report.update(status="failed",reason=reason,save_written=save_written)
        if receipt is not None:
            try:
                emit(receipt,report)
            except Exception:
                pass
        print("SAVE_REWRITE_FAILED",report["stage"],reason,"save_written="+str(save_written),file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
