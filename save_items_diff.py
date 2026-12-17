"""Quantity and conversion checks for save_items.py receipts. Pure stdlib."""
import json
import runpy
import sys
from pathlib import Path

# Isolated Python does not put the script directory on sys.path.
try:
    _scan = runpy.run_path(str(Path(__file__).with_name("save_items.py")))
except Exception:
    sys.exit("SAVE_ITEMS_DIFF_FAILED cannot load the companion save_items.py")
require = _scan["require"]
path_ok = _scan["path_ok"]
BUCKETS = ("non_spoiling", "spoilable", "unknown")


def number(x):
    require(type(x) is int and x >= 0, "invalid amount")
    return x


def read_json(path):
    with Path(path).open("r", encoding="utf-8-sig") as src:
        return json.load(src)


def read_totals(report):
    require(report["format"] == _scan["FORMAT"] and report["mount"] == _scan["RULES"]["mount"],
            "wrong report format or legacy mount")
    table = {}
    for kind in ("items", "storage"):
        seen = set()
        for row in report[kind]:
            path = row["class_path"]
            require(path_ok(path) and path not in seen and row["origin"] == _scan["origin"](path) and
                    path == row["package"] + "." + row["class_name"], "invalid or duplicate class")
            seen.add(path)
            record = table.setdefault(path,[0,0,0])
            if kind == "items":
                record[0] = number(row["physical"]["quantity"])
            else:
                record[1] = number(row["quantity"])
                record[2] = number(row["missing_count"])
    for scope in ("totals","legacy"):
        vals = [v for p,v in table.items() if scope=="totals" or _scan["origin"](p)=="legacy"]
        totals = report[scope]
        require(sum(v[0] for v in vals) == number(totals["physical"]["quantity"]) and
                sum(v[1] for v in vals) == number(totals["storage_quantity"]) and
                sum(v[0]+v[1] for v in vals) == number(totals["combined_quantity"]) and
                sum(v[2] for v in vals) == number(totals["storage_missing_count"]),
                "report totals do not balance")
    return table


def index_map(mapping):
    require(mapping["format"] == "asa-remap-v1" and mapping["mount"] == _scan["RULES"]["mount"], "wrong remap format")
    destinations, old = {},set()
    for pair in mapping["entries"]+mapping.get("transport",[]):
        src,dest,spoil = pair["old"],pair["new"],pair["spoilable"]
        require(path_ok(src) and src.startswith(_scan["RULES"]["mount"]) and path_ok(dest) and dest.startswith("/Game/"),
                "expected complete old and stock paths")
        require(src.casefold() not in old and (spoil is None or type(spoil) is bool),
                "ambiguous source or invalid spoilable value")
        old.add(src.casefold())
        bucket = "unknown" if spoil is None else "spoilable" if spoil else "non_spoiling"
        target = destinations.setdefault(dest,(bucket,[]))
        require(target[0]==bucket,"conflicting spoil classification")
        target[1].append(src)
    require(old and len({k.casefold() for k in destinations})==len(destinations),
            "empty or ambiguous destination map")
    return destinations


def amount(table,paths):
    objects,stores,unknown = 0,0,0
    for path in paths:
        a,b,c = table.get(path,(0,0,0))
        objects += a
        stores += b
        unknown += c
    return dict(physical=objects, storage=stores, total=objects+stores, missing_storage_counts=unknown)


def health(report):
    stats = report["stats"]
    risks = {k:number(stats[k]) for k in (
        "unmatched_owners","unmatched_inverse_links","duplicate_inverse_links","storage_inventory_overlap",
        "storage_bag_missing","storage_bag_duplicate","unclassified_object_matches",
        "inline_legacy_hints","custom_legacy_hints","unassigned_resource_records",
        "unassigned_resource_quantity","other_array_layouts") if stats.get(k)}
    if stats.get("unresolved_buff_rows"):
        risks["unresolved_buff_rows"] = number(stats["unresolved_buff_rows"])
    if report["references"]["name_table"]["unclassified_only"]:
        risks["unresolved_names"] = number(report["references"]["name_table"]["unclassified_only"])
    return risks


def compare(before,after,mapping):
    left,right = read_totals(before),read_totals(after)
    routes = index_map(mapping)
    groups = {k:[] for k in BUCKETS}
    accounted, old_sources = set(),set()
    remained,storage_shifts,missing = [],[],[]
    expected_total = pure_total = remaining_total = 0
    for dest,(bucket,old) in sorted(routes.items()):
        accounted.update([dest,*old])
        old_sources.update(old)
        prior = amount(left,old)
        stock = amount(left,[dest])
        total = amount(left,[dest,*old])
        pure = amount(right,[dest])
        remaining = amount(right,old)
        kept = amount(right,[dest,*old])
        expected_total += total["total"]
        pure_total += pure["total"]
        remaining_total += remaining["total"]
        delta_stock = pure["total"] - total["total"]
        delta_all = kept["total"] - total["total"]
        if remaining["total"]:
            remained.append(dict(stock=dest,old_classes=old,**remaining))
        if total["missing_storage_counts"] or kept["missing_storage_counts"]:
            missing.append(dict(stock=dest,before=total["missing_storage_counts"],after=kept["missing_storage_counts"]))
        if not delta_all and total["storage"] != kept["storage"]:
            storage_shifts.append(dict(stock=dest,delta_storage=kept["storage"]-total["storage"],
                                        delta_physical=kept["physical"]-total["physical"]))
        # A residual old copy matters even if enough stock items were issued.
        if delta_all or delta_stock:
            groups[bucket].append(dict(stock=dest,old_classes=old,before_legacy=prior,before_stock=stock,
                before_total=total["total"],after_stock=pure,after_legacy=remaining,
                delta_stock=delta_stock,delta_combined=delta_all))
    unmapped, residual, other = [],[],[]
    for path in sorted((left.keys() | right.keys()) - accounted):
        old = amount(left,[path])
        new = amount(right,[path])
        is_old = _scan["origin"](path)=="legacy"
        if is_old and (new["total"] or new["missing_storage_counts"]):
            residual.append(dict(class_path=path,**new))
        if old["total"] != new["total"]:
            (unmapped if is_old else other).append(dict(class_path=path,before=old,after=new,
                                                       delta=new["total"]-old["total"]))
    counts = {k:len(g) for k,g in groups.items()}
    refs = after["references"]
    outstanding = {kind:number(refs[kind]["occurrences"]) for kind in ("non_item","inside_item")}
    outstanding["class_rows"] = number(refs["class_rows"])
    outstanding["storage_missing_count"] = number(after["legacy"]["storage_missing_count"])
    outstanding["engrams"] = number(after["legacy"]["engram"]["stacks"])
    outstanding["blueprints"] = number(after["legacy"]["blueprint"]["stacks"])
    outstanding["physical_stacks"] = number(after["legacy"]["physical"]["stacks"])
    outstanding["storage_records"] = number(after["legacy"]["storage_records"])
    if "player_slot_defaults" in refs:
        outstanding["player_slot_defaults"] = number(refs["player_slot_defaults"]["occurrences"])
    return dict(format="asa-save-diff-v1",
        mode="legacy_plus_stock_to_stock",
        mapping_rows=len(old_sources), destination_classes=len(routes),
        difference_count=sum(counts.values())+len(unmapped), mapped_counts=counts,
        before_mapped=expected_total, after_mapped_stock=pure_total, after_mapped_legacy=remaining_total,
        mapped_differences=groups, unmapped_legacy_differences=unmapped,
        other_changes=other, storage_shifts=storage_shifts,
        after_legacy_references=outstanding, after_legacy_classes_with_quantity=remained,
        unmapped_legacy_remaining=residual, missing_storage_counts=missing,
        linkage_warnings={"before":health(before),"after":health(after)})


def main(args):
    parser = _scan["Command"](description="Compare old plus stock against new stock, including transport entries.",
                              epilog="Exit 0: balanced. Exit 2: differences. Exit 1: error.")
    parser.add_argument("before",help="Inventory report from the original save")
    parser.add_argument("after",help="Inventory report from the rewritten or re-saved copy")
    parser.add_argument("output",help="New .json comparison report")
    parser.add_argument("--map",dest="mapping",required=True,help="Same mapping JSON used for migration")
    opts = parser.parse_args(args)
    try:
        mapping = _scan["load_rules"](opts.mapping)
        require(not Path(opts.before).samefile(opts.after),"use two separate reports")
        report = compare(read_json(opts.before),read_json(opts.after),mapping)
        report["includes_transport"] = bool(mapping.get("transport"))
        count = report["difference_count"]
        _scan["write_json"](opts.output,report)
        print("SAVE_ITEMS_DIFF mode=%s differences=%d other_changes=%d" %
              (report["mode"],count,len(report["other_changes"])))
        remaining = report["after_legacy_references"]
        if remaining["physical_stacks"] or remaining["storage_records"] or remaining["non_item"]:
            print("SAVE_ITEMS_REMAINING physical=%d storage=%d non_item=%d" %
                  (remaining["physical_stacks"],remaining["storage_records"],remaining["non_item"]))
        return 2 if (count or report["other_changes"] or report["storage_shifts"] or
                     remaining["physical_stacks"] or remaining["storage_records"] or
                     remaining["non_item"]) else 0
    except _scan["FormatError"] as exc:
        print("SAVE_ITEMS_DIFF_FAILED",exc,file=sys.stderr)
    except FileExistsError:
        print("SAVE_ITEMS_DIFF_FAILED choose a new output file",file=sys.stderr)
    except Exception as exc:
        print("SAVE_ITEMS_DIFF_FAILED",type(exc).__name__,file=sys.stderr)
    return 1


if __name__=="__main__":
    sys.exit(main(sys.argv[1:]))
