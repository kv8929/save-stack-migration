"""Read-only ASA SQLite save inventory audit. No identity fields leave the parser."""
import argparse
import json
import re
import sqlite3
import struct
import sys
import time
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

FORMAT = "asa-save-items-v1"
# A command processes a single mount. The sibling tools load these same
# validators and the same reader using runpy, even in isolated Python.
RULES = {}


def generated(package):
    return package + "." + package.rsplit("/", 1)[1] + "_C"


MAP_ROOTS = frozenset(("Aberration", "Dragontopia", "Extinction", "Fjordur", "Genesis", "Genesis2",
                       "LostColony", "LostIsland", "Ragnarok", "ScorchedEarth", "Valguero", "TheCenter",
                       "TheIsland", "CrystalIsles", "Astraeos", "Maps"))
KINDS = ("physical", "engram", "blueprint")
COUNT_KEYS = ("stacks", "quantity", "implicit_one", "owned", "owned_quantity", "unowned",
              "unowned_quantity", "dangling", "dangling_quantity")
CLASS = re.compile(r"/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*\.[A-Za-z0-9_-]+\Z")
PROP = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,89}\Z")
U32 = struct.Struct("<I").unpack_from
I32 = struct.Struct("<i").unpack_from
U16 = struct.Struct("<H").unpack_from
TAG = struct.Struct("<IB").unpack_from


class FormatError(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise FormatError(reason)


def name_at(names, token, role):
    if token not in names:
        # This is a technical name-table index, never a game row key.
        raise FormatError(f"KeyError stage=game.{role} key=SaveHeader.names[0x{token:08x}]")
    return names[token]


def path_ok(path):
    # Only a generated/native Unreal class identifier, never instance names,
    # strings from custom data, object paths or raw player-supplied labels.
    if not isinstance(path, str) or not CLASS.fullmatch(path) or re.search(r"\d{12,}", path):
        return False
    package, short = path.split(".")
    # FName keys are case-insensitive. Preserve the original strings for
    # reporting, and still insist on the exact generated class suffix.
    return path.startswith("/Script/") or (short.endswith("_C") and
        short[:-2].casefold() == package.rsplit("/",1)[1].casefold())


class Command(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(1, "Invalid arguments. See --help.\n")


def unique_fields(pairs):
    obj = {}
    for k,v in pairs:
        require(k not in obj, "duplicate JSON field")
        obj[k] = v
    return obj


def load_rules(path=None, mount=None):
    if path is None:
        config = dict(format="asa-remap-v1",mount=mount,entries=[])
    else:
        config = json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)
    require(isinstance(config,dict) and config.get("format") == "asa-remap-v1", "unknown mapping format")
    mount = config.get("mount")
    require(isinstance(mount,str) and re.fullmatch(r"/[A-Za-z0-9_-]+/",mount)
            and mount.lower() not in ("/game/","/script/","/engine/"), "invalid mod mount")
    entries = config.get("entries")
    transport = config.get("transport",[])
    require(isinstance(entries,list) and isinstance(transport,list)
            and (path is None or entries or transport), "supply a nonempty mapping")
    seen, targets = set(), {}
    for row in entries+transport:
        require(isinstance(row,dict) and set(row)=={"old","new","spoilable"}, "invalid entry fields")
        old,new,spoil = row["old"],row["new"],row["spoilable"]
        require(path_ok(old) and old.startswith(mount) and path_ok(new) and new.startswith("/Game/")
                and new.rsplit(".",1)[1].startswith("PrimalItem"), "invalid source or destination class")
        require(old.casefold() not in seen, "duplicate source class")
        seen.add(old.casefold())
        require(spoil is None or type(spoil) is bool, "spoilable must be a boolean or null")
        require(targets.setdefault(new.casefold(),(new,spoil)) == (new,spoil),
                "conflicting destination spelling or spoilage")
    sources = config.get("sources",{})
    require(isinstance(sources,dict) and set(sources) <= {
        "storage","crop","cooker","fuel","sorting","cooler","supply_filter","recipe"
    }, "unknown reference role")
    for role,paths in sources.items():
        require(isinstance(paths,list) and all(path_ok(p) and not p.startswith(("/Script/",mount)) for p in paths)
                and len(set(paths)) == len(paths), "invalid source class list")
    RULES.update(mount=mount, transport={r["old"]:r["new"] for r in transport})
    return config


def origin(path):
    if path.casefold().startswith(RULES["mount"].casefold()):
        return "legacy"
    if path.startswith("/Game/"):
        return "map" if path.split("/")[2] in MAP_ROOTS else "vanilla"
    if path.startswith(("/Script/", "/Engine/")):
        return "vanilla"
    return "other_mod"


def identity(path):
    require(path_ok(path), "invalid class reference")
    package, short = path.split(".")
    return {"class_path": path, "package": package, "class_name": short, "origin": origin(path)}


def fstring_end(blob, pos):
    n = I32(blob, pos)[0]
    end = pos + 4 + (n if n >= 0 else -2*n)
    require(end <= len(blob) and (not n or blob[end-1] == 0) and (n >= 0 or blob[end-2] == 0),
            "invalid string framing")
    return end, n


def dictionary(data):
    # ASA SaveHeader refers to a map of name tokens at byte 10.
    start = U32(data, 10)[0]
    size = U32(data, start)[0]
    require(14 <= start < len(data) and 0 < size <= (len(data)-start)//8, "unknown name table layout")
    pos, names = start+4, {}
    for _ in range(size):
        token = U32(data, pos)[0]
        pos += 4
        end, n = fstring_end(data, pos)
        require(token not in names, "duplicate name key")
        names[token] = data[pos+4:end].decode("utf-16le" if n < 0 else "utf-8").rstrip("\0")
        pos = end
    require(pos == len(data) and {"None","StructProperty"} <= set(names.values()),
            "unknown name table boundary")
    return names, start


def prop_start(b):
    count = U32(b, 12)[0]
    require(1 <= count <= 128 and U32(b,4)[0] == 0 and U32(b,8)[0] == 0, "unknown object header")
    p = 16
    for _ in range(count):
        p = fstring_end(b,p)[0]
    return p+6


def tags(blob, start, stop, names):
    # FName, recursive FPropertyTypeName, length, tag flags, optional index/GUID.
    while start+8 <= stop:
        pos = start
        key = name_at(names,U32(blob,pos)[0],"property")
        pos += 8
        if key == "None":
            return
        pending, types = 1, []
        while pending:
            types.append(name_at(names,U32(blob,pos)[0],"property_type"))
            pending += U32(blob,pos+8)[0]-1
            if len(types)>32 or pending>32:
                raise FormatError("invalid property type tree")
            pos += 12
        length, flags = TAG(blob,pos)
        pos += 5 + (4 if flags & 1 else 0) + (16 if flags & 2 else 0)
        if flags & ~27 or pos + length > stop:
            raise FormatError("unrecognized property boundary")
        yield key, types, pos, length, flags
        start = pos + length
    raise FormatError("unterminated property stream")


def class_path(value):
    # Class-valued ObjectProperty names carry an extra class type prefix.
    for prefix in ("BlueprintGeneratedClass ", "Class "):
        if value.startswith(prefix):
            value = value[len(prefix):]
    return value if path_ok(value) else None


def object_array(b, p, size):
    end = p+size
    n = U32(b,p)[0]
    p += 4
    require(n <= size//2, "bad reference count")
    for _ in range(n):
        kind = U16(b,p)[0]
        step = {0:18, 1:10}.get(kind)
        if not step or p+step > end:
            raise FormatError("unknown object array layout")
        yield kind,p
        p += step
    require(p == end, "trailing object array data")


def empty_counts():
    return {k:0 for k in COUNT_KEYS}


def add_counts(slot, amount, implicit, location):
    slot["stacks"] += 1
    slot["quantity"] += amount
    slot["implicit_one"] += int(implicit)
    slot[location] += 1
    slot[location+"_quantity"] += amount


def summary(rows):
    result = {"classes":len(rows)}
    for kind in KINDS:
        result[kind] = {k:sum(row[kind][k] for row in rows) for k in COUNT_KEYS}
        result[kind]["classes"] = sum(bool(row[kind]["stacks"]) for row in rows)
    result["all_stacks"] = sum(result[k]["stacks"] for k in KINDS)
    result["both_flags"] = sum(row["both_flags"] for row in rows)
    return result


def reference_stats(counter, records):
    sources = defaultdict(Counter)
    targets = Counter()
    for (source,field,dest),n in counter.items():
        sources[source][field] += n
        targets[dest] += n
    return dict(occurrences=sum(counter.values()), records=records,
                sources=[dict(class_name=k, occurrences=sum(v.values()), properties=dict(sorted(v.items())))
                         for k,v in sorted(sources.items())],
                targets=[dict(class_path=k,occurrences=v) for k,v in sorted(targets.items())])


def default_slots(data):
    """Recognize only the inline indexed ObjectProperty. Never read out player fields."""
    prefix = b"BlueprintGeneratedClass "
    field = b"PlayerState_DefaultItemSlotClasses\0"
    typ = b"ObjectProperty\0"
    header = struct.pack("<I",len(field))+field+struct.pack("<I",len(typ))+typ+b"\0"*4
    for found in re.finditer(re.escape(RULES["mount"].encode()),data):
        p = found.start()-len(prefix)
        tag = p-17-len(header)
        if tag < 0 or data[tag:p-17] != header or data[p:found.start()] != prefix:
            continue
        size = U32(data,p-17)[0]
        length = I32(data,p-4)[0]
        if not (data[p-13] == 1 and U32(data,p-8)[0] == 1 and
                1 < length <= 1024 and size == 8+length and p+length <= len(data)
                and data[p+length-1] == 0):
            continue
        path = data[found.start():p+length-1].decode("ascii",errors="replace")
        if path.startswith(RULES["mount"]) and path_ok(path):
            yield path


class Audit:
    def __init__(self, db):
        self.db = db
        header = db.execute("SELECT value FROM custom WHERE key='SaveHeader'").fetchone()
        require(header is not None, "SaveHeader not found")
        self.names,self.table_start = dictionary(header[0])
        self.old = {}
        mount = RULES["mount"].casefold()
        for key,text in self.names.items():
            if mount not in text.casefold():
                continue
            path = class_path(text)
            if path is not None and not path.casefold().startswith(mount):
                continue  # The same word in a subfolder is not a mod mount.
            self.old[key] = path
        require(all(self.old.values()), "unrecognized legacy class path")
        self.used = set()
        self.unknown = set()
        self.ref = {"non_item":Counter(), "inside_item":Counter()}
        self.ref_rows = Counter()
        self.slot_refs = Counter()
        self.case_variants = set()
        self.unresolved_buffs = set()
        self.stats = Counter()
        self.classes = {}
        self.storage = {}
        self.storage_bags = []
        self.owners = {}
        self.inverse = {}
        self.all_objects = {}
        self.classes_seen = {}

    def checked_source(self, token):
        if token not in self.classes_seen:
            path = name_at(self.names,token,"class")
            require(path_ok(path), "unsupported game class name")
            if not path.startswith("/Script/") and path != generated(path.split(".")[0]):
                self.case_variants.add(token)
            self.classes_seen[token] = path
        return self.classes_seen[token]

    def add_storage(self, name, resource, count, owner_bag):
        # After a class has been removed the numeric field can outlive its
        # class pointer. Never charge such a remainder to an inferred item.
        if resource is None:
            self.stats["unassigned_resource_records"] += 1
            if count is not None:
                require(count >= 0, "negative unassigned quantity")
                self.stats["unassigned_resource_quantity"] += count
            return
        row = self.storage.setdefault(resource, dict(identity(resource), records=0, quantity=0,
                                                       missing_count=0, sources=Counter()))
        row["records"] += 1
        row["sources"][name] += 1
        if count is None:
            row["missing_count"] += 1
        else:
            require(count >= 0, "negative storage quantity")
            row["quantity"] += count
        self.storage_bags.append(owner_bag)

    def add_item(self, key, path, props):
        eng = props.get("bIsEngram",False)
        bp = props.get("bIsBlueprint",False)
        kind = "engram" if eng else "blueprint" if bp else "physical"
        if path not in self.classes:
            self.classes[path] = dict(identity(path), **{k:empty_counts() for k in KINDS},both_flags=0)
        row = self.classes[path]
        row["both_flags"] += int(eng and bp)
        inv = props.get("OwnerInventory")
        qty = props.get("ItemQuantity",1)
        require(qty >= 0, "negative item quantity")
        self.owners[key] = inv
        state = "unowned" if not inv else "owned" if inv in self.all_objects else "dangling"
        add_counts(row[kind],qty,"ItemQuantity" not in props,state)

    def verified_buff(self, b):
        # A known non-item record may have lost its class dictionary entry.
        # Require the complete typed layout and no embedded legacy references.
        if (len(b) < 24 or U32(b,12)[0] != 1 or
                not re.fullmatch(rb"[A-Za-z_][A-Za-z_0-9]*_Buff_C_[0-9]+\x00",b[20:20+U32(b,16)[0]])):
            return False
        fields = list(tags(b,prop_start(b),len(b),self.names))
        layout = [(n,t,l,f) for n,t,_,l,f in fields]
        expected = [("BuffStartTime",["DoubleProperty"],8,0)]
        expected.extend((n,["ObjectProperty"],18,0) for n in ("MyBuffPersistentData","Owner","Instigator"))
        expected.extend((n,["DoubleProperty"],8,0) for n in ("LastEnterStasisTime","OriginalCreationTime"))
        return (layout == expected and len(b)-fields[-1][2]-8 == 28
                and all(b[p:p+2] == b"\0\0" for _,_,p,l,_ in fields if l==18)
                and RULES["mount"].encode() not in b and RULES["mount"].encode("utf-16le") not in b
                and not any(struct.pack("<I",tok) in b for tok in self.old))

    def read_record(self, key,b):
        token = U32(b,0)[0]
        if token not in self.names and self.verified_buff(b):
            self.unresolved_buffs.add(key)
            self.stats["unresolved_buff_rows"] += 1
            return
        path = self.checked_source(token)
        if token in self.case_variants:
            self.stats["case_variant_rows"] += 1
        short = path.rsplit(".",1)[1]
        start = prop_start(b)
        if short == "AnimSequence" and start == len(b)+1:
            self.stats["opaque_animation_rows"] += 1
            return
        require(start+8 <= len(b), "unknown object record")
        attr, fields = {}, {}
        if b"ItemQuantity\0" in b:
            self.stats["inline_quantity_hints"] += 1
        if RULES["mount"].encode("ascii") in b or RULES["mount"].encode("utf-16le") in b:
            self.stats["inline_legacy_hints"] += 1
        selected = None
        # A position is counted only once. Validate the surrounding UE type
        # before treating any match as a live class reference.
        def reference(field, pos):
            dest = U32(b,pos+2)[0]
            if dest in self.old and U32(b,pos+6)[0] == 0:
                require(PROP.fullmatch(field) is not None, "unexpected field name")
                fields[pos] = (field,dest)
        last = start
        for name, ts, pos, n, fl in tags(b,start,len(b),self.names):
            last = pos+n
            typ = ts[0]
            if name == "ItemID" and ts[:2] == ["StructProperty","ItemNetID"]:
                attr["item"] = True
            if name in ("bIsEngram","bIsBlueprint"):
                require(typ == "BoolProperty" and n==0, "unrecognized item flag")
                attr[name] = bool(fl & 16)
            if name in ("ItemQuantity","ResourceCount"):
                require(typ == "IntProperty" and n==4 and name not in attr, "unrecognized quantity field")
                attr[name] = I32(b,pos)[0]
            if typ == "ObjectProperty":
                if n==18 and U16(b,pos)[0]==0:
                    if name in ("OwnerInventory","MyInventoryComponent"):
                        link = b[pos+2:pos+18]
                        if any(link):
                            attr[name] = link
                if n==10 and U16(b,pos)[0]==1:
                    reference(name,pos)
                    if name == "SelectedResourceClass":
                        selected = class_path(name_at(self.names,U32(b,pos+2)[0],"storage_class"))
                        require(selected and U32(b,pos+6)[0]==0,"invalid storage reference")
            if typ == "ArrayProperty" and ts[1:2] == ["ObjectProperty"]:
                if name in ("InventoryItems","EquippedItems"):
                    for code,site in object_array(b,pos,n):
                        if code==0:
                            item = b[site+2:site+18]
                            if any(item):
                                if item in self.inverse:
                                    self.stats["duplicate_inverse_links"] += 1
                                self.inverse[item] = key
                                self.stats[name] += 1
                        else:
                            reference(name,site)
                elif self.old and b.find(b"\x01\x00",pos+4,last)>=0:
                    try:
                        for code,site in object_array(b,pos,n):
                            if code==1:
                                reference(name,site)
                    except FormatError:
                        self.stats["other_array_layouts"] += 1
        require(last+8 <= len(b), "missing terminator")
        is_item = bool(attr.get("item"))
        if short.startswith(("PrimalItem","ASAItem")) and not is_item:
            raise FormatError("item class without ItemNetID")
        if is_item:
            # Secondary check only. Never store or emit the instance suffix.
            prefix = (short+"_").encode("ascii")
            if b.startswith(prefix,20):
                self.stats["matching_item_class_prefixes"] += 1
            self.add_item(key,path,attr)
        if token in self.old:
            self.used.add(token)
            self.stats["legacy_class_rows"] += 1
            if not is_item:
                self.stats["legacy_non_item_class_rows"] += 1
        if selected or "ResourceCount" in attr:
            self.add_storage(short,selected,attr.get("ResourceCount"),attr.get("MyInventoryComponent"))
        if not self.old:
            return
        # Find nested class-valued fields inside resource structs without
        # interpreting arbitrary serialized objects as inventory items.
        site = b.find(b"\x01\x00",start)
        while 0 <= site <= len(b)-10:
            dest = U32(b,site+2)[0]
            if dest in self.old and U32(b,site+6)[0] == 0 and site not in fields:
                nested = self.names.get(U32(b,site-25)[0])
                if (site+10 <= last and nested is not None and PROP.fullmatch(nested)
                        and self.names.get(U32(b,site-17)[0]) == "ObjectProperty"
                        and b[site-9:site] == b"\x00"*4 + b"\x0a\x00\x00\x00\x00"):
                    reference(nested,site)
                else:
                    self.stats["unclassified_object_matches"] += 1
                    self.unknown.add(dest)
            site = b.find(b"\x01\x00",site+2)
        if fields:
            kind = "inside_item" if is_item else "non_item"
            self.ref_rows[kind] += 1
            for field,dest in fields.values():
                self.ref[kind][short,field,self.old[dest]] += 1
                self.used.add(dest)

    def check_unresolved(self):
        # Before calling a table entry unused, conservatively also look for
        # its raw token elsewhere. Raw matches are *never* promoted to live
        # references. Check extra custom blobs but do not deserialize them.
        pending = self.old.keys() - self.used - self.unknown
        def audit(buf):
            for token in tuple(pending):
                if struct.pack("<I",token) in buf:
                    pending.remove(token)
                    self.unknown.add(token)
        for label,raw in self.db.execute("select key,value from custom"):
            payload = raw[:self.table_start] if label == "SaveHeader" else raw
            if RULES["mount"].encode() in payload or RULES["mount"].encode("utf-16le") in payload:
                self.stats["custom_legacy_hints"] += 1
                if label == "GameModeCustomBytes":
                    slots = Counter(default_slots(payload))
                    self.slot_refs.update(slots)
                    if (slots and sum(slots.values()) == payload.count(RULES["mount"].encode())
                            and RULES["mount"].encode("utf-16le") not in payload):
                        self.stats["classified_slot_blobs"] += 1
            if pending:
                audit(payload)
        if not pending:
            return
        # Batching reduces Python overhead. Recheck the individual records so
        # an accidental cross-boundary match does not count.
        for block in iter_batches(self.db.execute("select value from game")):
            joined = b"".join(block)
            for token in tuple(pending):
                needle = struct.pack("<I",token)
                if needle in joined and any(needle in row for row in block):
                    self.unknown.add(token)
                    pending.remove(token)
            if not pending:
                return

    def run(self):
        rows = self.db.execute("select key,substr(value,1,4) from game")
        for key,raw in rows:
            require(type(key) is bytes and len(key)==16 and key not in self.all_objects, "unexpected object key")
            self.all_objects[key] = U32(raw,0)[0]
        for key,b in self.db.execute("select key,value from game"):
            self.read_record(key,b)
        self.check_unresolved()
        stats = self.stats
        bag_rows = set(self.storage_bags)
        associated = {v for v in self.owners.values() if v} | set(self.inverse.values())
        require(self.unresolved_buffs.isdisjoint(associated | bag_rows | self.inverse.keys()),
                "unresolved class has inventory links")
        stats["storage_inventory_overlap"] = len(bag_rows & associated)
        stats["storage_bag_missing"] = sum(k not in self.all_objects for k in self.storage_bags)
        stats["storage_bag_duplicate"] = len(self.storage_bags)-len(bag_rows)
        stats["owner_links"] = sum(v is not None for v in self.owners.values())
        stats["unmatched_owners"] = sum(v is not None and self.inverse.get(k)!=v for k,v in self.owners.items())
        stats["unmatched_inverse_links"] = sum(self.owners.get(k)!=v for k,v in self.inverse.items())
        stats["matched_links"] = stats["owner_links"]-stats["unmatched_owners"]
        stats["game_rows"] = len(self.all_objects)
        stats["name_entries"] = len(self.names)
        for key in ("InventoryItems","EquippedItems","duplicate_inverse_links","unclassified_object_matches",
                    "opaque_animation_rows","legacy_class_rows","legacy_non_item_class_rows"):
            stats[key] += 0
        for k in ("inline_quantity_hints","inline_legacy_hints","custom_legacy_hints","matching_item_class_prefixes"):
            stats[k] += 0
        refs = {k:reference_stats(v,self.ref_rows[k]) for k,v in self.ref.items()}
        if self.case_variants:
            stats["case_variant_classes"] = len(self.case_variants)
        if self.slot_refs:
            refs["player_slot_defaults"] = dict(occurrences=sum(self.slot_refs.values()),
                targets=[dict(class_path=p,occurrences=n) for p,n in sorted(self.slot_refs.items())])
        refs["name_table"] = dict(legacy_names=len(self.old), used=len(self.used),
            unclassified_only=len(self.unknown-self.used), unused=len(self.old.keys()-self.used-self.unknown))
        refs["class_rows"] = stats["legacy_class_rows"]
        items = [self.classes[k] for k in sorted(self.classes)]
        stored = [self.storage[k] for k in sorted(self.storage)]
        old = [r for r in items if r["origin"]=="legacy"]
        def rollup(objects, resources):
            out = summary(objects)
            out["storage_records"] = sum(row["records"] for row in resources)
            out["storage_classes"] = len(resources)
            out["storage_quantity"] = sum(row["quantity"] for row in resources)
            out["storage_missing_count"] = sum(row["missing_count"] for row in resources)
            out["combined_quantity"] = out["physical"]["quantity"]+out["storage_quantity"]
            out["combined_classes"] = len({row["class_path"] for row in objects if row["physical"]["stacks"]} |
                                          {row["class_path"] for row in resources if row["quantity"]})
            return out
        travel = [r for r in old if r["class_path"] in RULES["transport"]]
        return {"format":FORMAT, "mount":RULES["mount"], "stats":dict(stats),
            "totals":rollup(items,stored),
            "legacy":rollup(old,[r for r in stored if r["origin"]=="legacy"]),
            "travel":rollup(travel,[r for r in stored if r["class_path"] in RULES["transport"]]),
            "items":items,"storage":stored,"references":refs}


def iter_batches(cursor):
    while True:
        rows = cursor.fetchmany(2048)
        if not rows:
            break
        yield [r[0] for r in rows]


def read_save(source):
    path = Path(source).resolve(strict=True)
    require(path.is_file() and path.suffix.lower()==".ark","expected a local .ark file")
    before = path.stat()
    def check_sidecars():
        for suffix in ("-wal","-journal"):
            side = path.with_name(path.name+suffix)
            require(not side.exists() or side.stat().st_size==0,
                    "use a consistent offline copy without pending SQLite writes")
    check_sidecars()
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        require({k for k,t in db.execute("SELECT name,type FROM sqlite_master") if t=="table"}
                >= {"game","custom"}, "missing ASA SQLite tables")
        result = Audit(db).run()
    check_sidecars()
    after = path.stat()
    require((before.st_size,before.st_mtime_ns)==(after.st_size,after.st_mtime_ns),
            "source changed during analysis")
    return result


def write_json(out, result):
    out = Path(out)
    require(out.suffix.lower()==".json","choose a new JSON file")
    content = json.dumps(result,ensure_ascii=True,indent=2,allow_nan=False)+"\n"
    with out.open("x",encoding="utf8",newline="\n") as target:
        target.write(content)


def main(args):
    parser = Command(description="Audit a stopped, offline ASA SQLite save. Output contains class totals.")
    parser.add_argument("save", help="Input .ark file")
    parser.add_argument("output", help="New inventory JSON report")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--map",dest="mapping",help="Mapping JSON used by all three commands")
    group.add_argument("--mount",help="Discovery only. Supply the exact /MountName/ with slashes")
    opts = parser.parse_args(args)
    stage = "configuration"
    try:
        load_rules(opts.mapping,opts.mount)
        start = time.perf_counter()
        stage = "read_save"
        report = read_save(opts.save)
        stage = "write_json"
        write_json(opts.output,report)
        print("SAVE_ITEMS_OK rows=%d stacks=%d physical=%d legacy=%d seconds=%.3f" % (
            report["stats"]["game_rows"],report["totals"]["all_stacks"],
            report["totals"]["physical"]["quantity"], report["legacy"]["physical"]["quantity"],
            time.perf_counter()-start))
        if report["stats"]["opaque_animation_rows"]:
            print("SAVE_ITEMS_OPAQUE AnimSequence=%d" % report["stats"]["opaque_animation_rows"])
        if report["stats"].get("unresolved_buff_rows"):
            print("SAVE_ITEMS_UNRESOLVED verified_non_item_buff=%d" % report["stats"]["unresolved_buff_rows"])
        return 0
    except FormatError as exc:
        print("SAVE_ITEMS_FAILED",type(exc).__name__,str(exc) if "stage=" in str(exc)
              else f"stage={stage} {exc}",file=sys.stderr)
    except FileExistsError:
        print("SAVE_ITEMS_FAILED FileExistsError stage=write_json choose a new output file",file=sys.stderr)
    except Exception as exc:
        print("SAVE_ITEMS_FAILED",type(exc).__name__,"stage="+stage,file=sys.stderr)
    return 1


if __name__=="__main__":
    sys.exit(main(sys.argv[1:]))
