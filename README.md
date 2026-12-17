# Offline stack migration for ASA saves

Use these three Python commands to inspect an offline SQLite world save, move supported item references to stock classes in a new copy, and compare quantities before and after the change.

A remap-style stacking mod can give harvested and crafted items their own mod classes. Storage, recipes and device settings can also point at those classes. Removing the mod first can leave the game unable to load those items, and saving again can discard the associated contents.

**Always keep an untouched backup from before removal.** Use these tools at your own risk. They cannot recover items that have already disappeared. They do not start the game, install mods, change server settings or deploy the result.

## Requirements

- Python 3.11 or later with the standard library, including `sqlite3`. No extra packages or game development tools are required. Run `python --version` first.
- A consistent, stopped-server copy of an ASA SQLite `.ark` file. The writer checks the schema, the name table and the journal mode. It supports the two-table layout with `game` and `custom` and the delete journal mode. If a journal, WAL or shared-memory sidecar is present, obtain a clean offline backup. Do not delete sidecars to bypass the check.
- Disk space for a second world save, a temporary SQLite journal and reports. Use a local filesystem with exclusive file creation and rename support. On non-Windows systems, publication uses hard links within each output directory.
- A verified class mapping for your installed versions. The example is specific to one configuration. **Check it before using it.** A wrong mapping can pass a quantity check while producing the wrong item.

Keep all three scripts together. Run commands from this directory and replace `path/to` with an existing private work directory. Each output name must be new. Run one step at a time and check the exit status before continuing. All commands support `--help`.

## Migration

1. Stop the server and disable automatic restarts. Back up the world, profiles, tribes, configuration and mod list together. Keep the original copy outside the work directory.
2. Confirm that the input is the intended world. Check representative inventory totals and storage contents against a known good save. If you used an in-game converter, compare its output with the pre-conversion backup first. An empty replacement world may also have zero legacy items.
3. Audit the input and review the report.

   ```sh
   python -I save_items.py path/to/source.ark path/to/before.json --map examples/remap.json
   ```

   `SAVE_ITEMS_OK` reports world rows, all item rows, physical quantity and old physical quantity. The last number excludes storage. Inspect `legacy.storage_quantity`, `references`, and `stats` even when it is zero. Separate lines identify opaque animation records and verified non-item buffs with missing class names.

4. Write a new file. Never point a running server at this directory.

   ```sh
   python -I save_rewrite.py path/to/source.ark path/to/updated.ark path/to/rewrite.json --map examples/remap.json
   ```

   - Exit **0** with `SAVE_REWRITE_OK` means the output passed SQLite integrity, row and quantity checks. Review `edits`, `per_item`, `skipped`, `recipes_verified` and both `oversize_` lists. The 10,000 threshold is a warning only. Check the actual stack limits on the destination for **every** item. The tool never splits stacks.
   - Exit **3** with `SAVE_REWRITE_NOT_NEEDED` means no eligible edits were found. No save or report is written. Check the world and mount again. If only intentionally preserved entries remain, test a copy of the original with the new configuration.
   - Exit **1** means stop. Inspect the error and any failure report, including `stage`, `unsupported` and `save_written`. A failure during final publication can leave a verified save without its report. Do not deploy a failed run.

5. Read the output independently and compare it with the original audit. Use the same mapping throughout.

   ```sh
   python -I save_items.py path/to/updated.ark path/to/after.json --map examples/remap.json
   python -I save_items_diff.py path/to/before.json path/to/after.json path/to/diff.json --map examples/remap.json
   ```

6. Require exit **0** and `differences=0 other_changes=0` before proceeding. Review warnings and preserved references. Configure suitable stock stack limits first. Place a copy of the output under the expected world filename on an isolated test server, with the old stacking mod removed and the remaining required mods installed.
7. Start that server. Check world identity, representative storage, inventories, crops, fuel, filters and custom recipes. Save again, stop the server, and copy its new save to the work directory. Audit it before normal play.

   ```sh
   python -I save_items.py path/to/resaved.ark path/to/resaved.json --map examples/remap.json
   python -I save_items_diff.py path/to/before.json path/to/resaved.json path/to/recheck.json --map examples/remap.json
   ```

   Explain every difference before deployment. Time, harvesting, fuel use and spoilage can change counts during play. If anything is missing or duplicated, stop and restore the complete backup with its previous configuration. Retain the backup after a successful migration.

## Reading the comparison

For each stock class the expected amount is the original stock plus all mapped old classes, including dedicated storage. Each physical item row counts as one stack. An omitted item quantity counts as one. An absent storage count adds zero and is flagged. Engrams and blueprints are separate from physical quantities.

- `delta_stock` is the new stock amount minus the expected amount. A negative value indicates a shortage. `delta_combined` also counts old items left behind. A zero combined difference with a stock shortage suggests incomplete conversion.
- The comparison groups differences by spoilage. `other_changes` lists changes outside the mapping. Also inspect `storage_shifts`, `linkage_warnings`, `missing_storage_counts` and `after_legacy_references`.
- The comparison exits **2** for differences, storage shifts or remaining old physical stacks, storage selections or non-item references. It exits **1** for input or processing errors. The summary counts alone do not cover all warnings.
- Queries and reference checks use live SQLite rows. Old names may remain in the name table and in unallocated pages. Searching the file for text cannot establish whether stock was lost.

## Building your mapping

Start with a copy of `examples/remap.json`. For discovery, supply the exact mod mount with both slashes, including the original spelling. Use the mount from a verified class path.

```sh
python -I save_items.py path/to/source.ark path/to/discovery.json --mount /OldMount/
```

1. Collect complete source paths from `items` and `storage` with origin `legacy`, and from the reference target lists. Check the exact mounted version's remap data or a verified stock-to-mod class list. Reverse each verified pair for this conversion. Never derive a stock class by removing a name suffix.
2. Set `format` to `asa-remap-v1` and `mount` to the exact mount. Each `entries` row has `old`, `new` and `spoilable`. Use complete generated class paths, such as `/OldMount/Folder/Item.Item_C` for the source and a verified stock `/Game/` item for the destination. Use JSON `true`, `false` or `null` for spoilage. Map each source once. Sources sharing a destination must agree on spelling and spoilage.
3. The optional `transport` list uses the same fields for verified one-for-one carrier items in inventories and storage. Remove unrelated entries. Both lists are included automatically. Products requiring quantity conversion are unsupported.
4. Under `sources`, list the **owning class paths** for each supported role. Confirm the property layout in your own save. Do not add a class just to suppress an error. Omit unused roles. Unknown reference layouts stop the rewrite.
5. Save the mapping as UTF-8 JSON. Substitute its path for `examples/remap.json` in every command. Re-run the audit with this mapping.

| Role | Eligible references |
| --- | --- |
| Physical inventory | Direct class of a mapped item with matching owner and inventory links |
| `storage` | `SelectedResourceClass`, preserving the separate resource count |
| `crop` | `PlantedCrop` for stock seeds |
| `cooler`, `supply_filter` | Class entries in `resourceNeeded` |
| `sorting` | Class entries in `SortingInputs` |
| `fuel` | Matching `FuelItemTrueClass` and `ReplicatedFuelItemClass` for verified fuels |
| `cooker` | Verified `AutoCraftItemClass` setting and supported cooking-station links |
| `recipe` | `ResourceItemType` inside typed custom resource requirements, preserving amounts and exact-match flags |

## Boundaries

The writer changes individual class references and appends required name-table entries. It checks unchanged records byte for byte and verifies edited records outside the approved offsets. It preserves old engram and blueprint rows, uncertain `ItemCustomClass` associations and recognized player default-slot settings. Supported stock custom-recipe blueprints can have their ingredient references updated. Check that crafting options still work after removal.

Only data represented in the supported world tables is covered. Embedded inventories of creatures in cryogenic storage, obelisk uploads, external cluster data, separate player profiles, tribe files, compressed payloads and arbitrary custom serialization are outside the audit. Quantity balance does not guarantee identical effects, ownership, spoilage timers or gameplay. The save retains private data. Keep saves and reports private.

Different SQLite builds can write different file headers. For byte-for-byte comparison use the same input, configuration, tools and SQLite build. A different hash alone is insufficient to diagnose a change in item quantities.

## License

MIT. See `LICENSE`.
