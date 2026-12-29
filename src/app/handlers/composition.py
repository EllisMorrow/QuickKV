# -*- coding: utf-8 -*-
"""Full composition mode handlers: modules, groups, options, documents, recognition, snippets, frameworks, backups, recovery."""
from dataclasses import asdict, replace
import os
from pathlib import Path

from app.protocol import AppError, CommandSpec
from core.composition.document import Choice, Document, Node, Token, new_id
from core.composition.groups import Catalog, Group, Module, Numeric, Option, TIMESTAMP_ID
from core.composition.recognition import Recognizer, attach_certain, is_modifier_order_canonical
from core.composition.store import read_composition_records
from core.composition.structure import clean_template_output, dimension_status, template_fragment
from core.transcription import transcribe


ALLOWED_PREF_KEYS = {
    "recognition": "bool",
    "observations": "bool",
    "backup_drafts": "bool",
    "hover": "bool",
    "transcribe_new_drafts": "bool",
    "continuous_suggestions": "bool",
    "backup_keep": "int",
    "group_favorites": "favorites",
}


def _load_catalog(store):
    if store is None:
        return Catalog.defaults()
    return Catalog.load(store.get("catalog"))


def _plain_word_set(ctx):
    words = set()
    for block in ctx.word_manager.word_blocks:
        if block.get("is_clipboard"):
            continue
        if "\n" not in block.get("full_content", "") and block.get("parent"):
            words.add(block["parent"])
    return frozenset(words)


def _find_module(catalog, module_id_or_name=None):
    if not module_id_or_name:
        return catalog.module()
    target = str(module_id_or_name).strip()
    for m in catalog.modules:
        if m.id == target:
            return m
    matches = [m for m in catalog.modules if m.name == target or m.name.casefold() == target.casefold()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise AppError(
            "INVALID_ARGUMENT",
            f"存在多个同名模块“{target}”，请使用模块 id。",
            mutated=False,
            details={"matches": [{"id": m.id, "name": m.name} for m in matches]},
        )
    raise AppError("NOT_FOUND", f"未找到组合输入模块：{target}", mutated=False)


def _find_group(catalog, group_id_or_name):
    target = str(group_id_or_name or "").strip()
    if not target:
        raise AppError("INVALID_ARGUMENT", "group 标识不能为空。", mutated=False)
    g = catalog.group(target)
    if g is not None:
        return g
    matches = [item for item in catalog.groups if item.name == target or item.name.casefold() == target.casefold()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise AppError(
            "INVALID_ARGUMENT",
            f"存在多个同名词组“{target}”，请使用词组 id。",
            mutated=False,
            details={"matches": [{"id": item.id, "name": item.name} for item in matches]},
        )
    raise AppError("NOT_FOUND", f"未找到词组：{target}", mutated=False)


def _serialize_candidate(candidate):
    return {
        "start": candidate.start,
        "end": candidate.end,
        "literal": candidate.literal,
        "certain": candidate.certain,
        "unassigned_main": candidate.unassigned_main,
        "prefix_order_canonical": all(
            getattr(interp, "prefix_order_canonical", True) for interp in candidate.interpretations
        ),
        "interpretations": [
            {
                "main": asdict(interp.main),
                "prefixes": [asdict(c) for c in interp.prefixes],
                "suffixes": [asdict(c) for c in interp.suffixes],
                "suggested_group": interp.suggested_group,
                "requires_confirmation": interp.requires_confirmation,
                "prefix_order_canonical": bool(getattr(interp, "prefix_order_canonical", True)),
                "certain": interp.certain,
            }
            for interp in candidate.interpretations
        ],
    }


def _token_prefix_order_canonical(token, catalog):
    if not token.main.group_id or len(token.prefixes) <= 1:
        return True
    group = catalog.group(token.main.group_id)
    if group is None:
        return True
    return is_modifier_order_canonical(token.prefixes, group.prefixes)


def _serialize_attached_token(token, catalog):
    data = asdict(token)
    data["prefix_order_canonical"] = _token_prefix_order_canonical(token, catalog)
    return data


def _recognize_document(
    doc,
    recognizer,
    catalog,
    plain_words,
    *,
    bounds=None,
    structured=True,
    strict_prefix_order=False,
    kv_only=False,
    ignore_markdown=False,
    summary_only=False,
):
    candidates = recognizer.scan(
        doc,
        bounds=bounds,
        structured=structured,
        strict_prefix_order=strict_prefix_order,
        kv_only=kv_only,
        ignore_markdown=ignore_markdown,
    )
    attached_doc = attach_certain(doc, candidates, plain_words=plain_words)

    existing_ids = {t.id for t in doc.tokens}
    new_tokens = [t for t in attached_doc.tokens if t.id not in existing_ids]
    auto_attached = [_serialize_attached_token(t, catalog) for t in new_tokens]
    needs_conf_candidates = [
        c for c in candidates if not (c.certain or (c.unassigned_main and c.literal in plain_words))
    ]
    needs_confirmation = [_serialize_candidate(c) for c in needs_conf_candidates]

    non_canonical_literals = []
    non_canonical_count = 0
    for c in candidates:
        if any(not getattr(interp, "prefix_order_canonical", True) for interp in c.interpretations):
            non_canonical_count += 1
            non_canonical_literals.append(c.literal)

    unique_auto = list(dict.fromkeys(t["literal"] for t in auto_attached))
    unique_needs = list(dict.fromkeys(c.literal for c in needs_conf_candidates))
    unique_non_canonical = list(dict.fromkeys(non_canonical_literals))

    if summary_only:
        return {
            "total_candidates": len(candidates),
            "auto_attached_count": len(auto_attached),
            "needs_confirmation_count": len(needs_confirmation),
            "non_canonical_prefix_count": non_canonical_count,
            "unique_auto_attached": unique_auto,
            "unique_needs_confirmation": unique_needs,
            "unique_non_canonical_prefix": unique_non_canonical,
        }

    return {
        "total_candidates": len(candidates),
        "auto_attached_count": len(auto_attached),
        "auto_attached_tokens": auto_attached,
        "needs_confirmation_count": len(needs_confirmation),
        "needs_confirmation": needs_confirmation,
        "non_canonical_prefix_count": non_canonical_count,
        "all_candidates": [_serialize_candidate(c) for c in candidates],
        "_unique_auto": unique_auto,
        "_unique_needs": unique_needs,
        "_unique_non_canonical": unique_non_canonical,
    }


def _collect_recognize_files(files_arg, dir_arg, *, glob_pattern="*.md", recursive=True):
    collected = []
    seen = set()

    def _add(p):
        resolved = p.resolve()
        key = os.path.normcase(str(resolved))
        if key not in seen:
            seen.add(key)
            collected.append(resolved)

    if files_arg is not None:
        if not isinstance(files_arg, list) or not all(isinstance(x, str) and x.strip() for x in files_arg):
            raise AppError("INVALID_ARGUMENT", "files 必须为非空文件路径字符串列表。", mutated=False)
        for item in files_arg:
            p = Path(item)
            if not p.is_file():
                raise AppError("NOT_FOUND", f"输入文件不存在：{item}", mutated=False)
            _add(p)

    if dir_arg is not None:
        d = Path(str(dir_arg))
        if not d.is_dir():
            raise AppError("NOT_FOUND", f"输入目录不存在：{dir_arg}", mutated=False)
        pattern = str(glob_pattern or "*.md")
        iterator = d.rglob(pattern) if recursive else d.glob(pattern)
        for p in sorted(iterator, key=lambda x: str(x).casefold()):
            if p.is_file():
                _add(p)

    return collected


def _serialize_document(revision, doc, anchor, cursor, candidate_spans=()):
    return {
        "revision": revision,
        "text": doc.text,
        "raw": doc.raw,
        "anchor": anchor,
        "cursor": cursor,
        "tokens": [asdict(t) for t in doc.tokens],
        "nodes": [
            {
                "id": n.id,
                "start": n.start,
                "collapsed": n.collapsed,
                "observation": n.observation,
                "statuses": [list(pair) for pair in n.statuses],
                "show_observations": n.show_observations,
            }
            for n in doc.nodes
        ],
        "candidate_spans": list(candidate_spans),
    }


def handle_comp_recognize(ctx, args, warnings):
    """Preview composition recognition over raw text, a module document, or batch files/directories."""
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    catalog = _load_catalog(store)
    structured = bool(args.get("structured", True))
    summary_only = bool(args.get("summary_only", False))
    strict_prefix_order = bool(args.get("strict_prefix_order", False))
    kv_only = bool(args.get("kv_only", False))
    ignore_markdown = bool(args.get("ignore_markdown", False)) or kv_only

    files_arg = args.get("files")
    dir_arg = args.get("dir")
    is_batch = files_arg is not None or dir_arg is not None

    if is_batch:
        if args.get("text") is not None or args.get("module") is not None:
            raise AppError("INVALID_ARGUMENT", "批量识别（files/dir）不能与 text 或 module 同时指定。", mutated=False)
        if args.get("start") is not None or args.get("end") is not None:
            raise AppError("INVALID_ARGUMENT", "批量识别（files/dir）不支持 start/end 选区参数。", mutated=False)
        target_files = _collect_recognize_files(
            files_arg,
            dir_arg,
            glob_pattern=args.get("glob") or "*.md",
            recursive=bool(args.get("recursive", True)),
        )
        recognizer = Recognizer(catalog)
        plain_words = _plain_word_set(ctx)

        per_file = []
        total_candidates = 0
        total_auto = 0
        total_needs = 0
        total_non_canonical = 0
        agg_auto = []
        agg_needs = []
        agg_non_canonical = []

        for path in target_files:
            content = path.read_text(encoding="utf-8", errors="replace")
            doc = Document.from_raw(content)
            res = _recognize_document(
                doc,
                recognizer,
                catalog,
                plain_words,
                structured=structured,
                strict_prefix_order=strict_prefix_order,
                kv_only=kv_only,
                ignore_markdown=ignore_markdown,
                summary_only=summary_only,
            )
            total_candidates += res["total_candidates"]
            total_auto += res["auto_attached_count"]
            total_needs += res["needs_confirmation_count"]
            total_non_canonical += res["non_canonical_prefix_count"]
            if summary_only:
                agg_auto.extend(res["unique_auto_attached"])
                agg_needs.extend(res["unique_needs_confirmation"])
                agg_non_canonical.extend(res["unique_non_canonical_prefix"])
                entry = {"path": str(path), **res}
            else:
                agg_auto.extend(res.pop("_unique_auto"))
                agg_needs.extend(res.pop("_unique_needs"))
                agg_non_canonical.extend(res.pop("_unique_non_canonical"))
                entry = {"path": str(path), **res}
            per_file.append(entry)

        return {
            "batch": True,
            "structured": structured,
            "summary_only": summary_only,
            "strict_prefix_order": strict_prefix_order,
            "kv_only": kv_only,
            "ignore_markdown": ignore_markdown,
            "total_files": len(target_files),
            "total_candidates": total_candidates,
            "auto_attached_count": total_auto,
            "needs_confirmation_count": total_needs,
            "non_canonical_prefix_count": total_non_canonical,
            "unique_auto_attached": list(dict.fromkeys(agg_auto)),
            "unique_needs_confirmation": list(dict.fromkeys(agg_needs)),
            "unique_non_canonical_prefix": list(dict.fromkeys(agg_non_canonical)),
            "files": per_file,
        }

    if args.get("text") is not None:
        doc = Document.from_raw(str(args["text"]))
        module_id = None
    else:
        module = _find_module(catalog, args.get("module"))
        module_id = module.id
        if store is not None:
            _, doc, _, _, _ = store.load_draft_with_candidates(module.id)
        else:
            doc = Document()

    bounds = None
    if args.get("start") is not None or args.get("end") is not None:
        start = int(args.get("start", 0))
        end = int(args.get("end", len(doc.text)))
        if not 0 <= start <= end <= len(doc.text):
            raise AppError("INVALID_ARGUMENT", "start/end 选区越界。", mutated=False)
        bounds = (start, end)

    recognizer = Recognizer(catalog)
    plain_words = _plain_word_set(ctx)
    res = _recognize_document(
        doc,
        recognizer,
        catalog,
        plain_words,
        bounds=bounds,
        structured=structured,
        strict_prefix_order=strict_prefix_order,
        kv_only=kv_only,
        ignore_markdown=ignore_markdown,
        summary_only=summary_only,
    )
    res.pop("_unique_auto", None)
    res.pop("_unique_needs", None)
    res.pop("_unique_non_canonical", None)

    out = {
        "module_id": module_id,
        "structured": structured,
        "strict_prefix_order": strict_prefix_order,
        "kv_only": kv_only,
        "ignore_markdown": ignore_markdown,
        **res,
    }
    if summary_only:
        out["summary_only"] = True
    return out


def handle_comp_reload_markdown(ctx, args, warnings):
    """Reload Markdown text into a brand new composition module with auto-recognition."""
    text = args.get("text")
    if text is None or not str(text).strip():
        raise AppError("INVALID_ARGUMENT", "text 不能为空。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)

    raw_text = str(text)
    doc = Document.from_raw(raw_text)
    plain_words = _plain_word_set(ctx)
    candidates = Recognizer(catalog).scan(doc, structured=True)
    attached = attach_certain(doc, candidates, plain_words=plain_words)
    pending_spans = [
        [c.start, c.end]
        for c in candidates
        if not (c.certain or (c.unassigned_main and c.literal in plain_words))
    ]

    name = str(args.get("name") or "").strip()
    if not name:
        first_line = next((line.strip().lstrip("-+*# ").strip() for line in doc.text.splitlines() if line.strip()), "")
        name = (first_line[:24] if first_line else "回载模块")
    module = Module(name=name, id="reload-" + new_id())
    updated_catalog = catalog.replace_module(module)
    if args.get("select", True):
        updated_catalog = replace(updated_catalog, selected_module=module.id)
    updated_catalog.validate()

    records = {"catalog": updated_catalog.to_record()}
    if args.get("select", True):
        records["active_session"] = module.id
    store.save_draft(module.id, 1, attached, 0, 0, records=records, candidate_spans=pending_spans)
    ctx.sync_composition_ui()
    return {
        "created": True,
        "module": asdict(module),
        "auto_attached_tokens": len(attached.tokens),
        "pending_candidate_count": len(pending_spans),
    }


def handle_comp_module_list(ctx, args, warnings):
    records = read_composition_records(ctx.paths.composition_db, ("catalog", "active_session"))
    catalog = Catalog.load(records.get("catalog"))
    active = records.get("active_session", catalog.selected_module)
    return {
        "selected_module": catalog.selected_module,
        "active_session": active,
        "total": len(catalog.modules),
        "items": [asdict(m) for m in catalog.modules],
    }


def handle_comp_module_get(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    return asdict(module)


def handle_comp_module_create(ctx, args, warnings):
    name = str(args.get("name") or "").strip()
    if not name:
        raise AppError("VALIDATION_ERROR", "模块名称不能为空。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    group_ids = tuple(str(g) for g in (args.get("groups") or ()))
    module = Module(
        name=name,
        groups=group_ids,
        shortcut=str(args.get("shortcut") or ""),
        show_observations=bool(args.get("show_observations", True)),
        scope_limited=bool(args.get("scope_limited", False)),
    )
    updated = catalog.replace_module(module)
    if args.get("select"):
        updated = replace(updated, selected_module=module.id)
    updated.validate()
    records = {"catalog": updated.to_record()}
    if args.get("select"):
        records["active_session"] = module.id
    store.set_records(records)
    ctx.sync_composition_ui()
    return {"created": True, "module": asdict(module)}


def handle_comp_module_update(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    updated_module = replace(
        module,
        name=str(args["name"]).strip() if args.get("name") is not None else module.name,
        groups=tuple(args["groups"]) if args.get("groups") is not None else module.groups,
        shortcut=str(args["shortcut"]) if args.get("shortcut") is not None else module.shortcut,
        show_observations=bool(args["show_observations"]) if args.get("show_observations") is not None else module.show_observations,
        scope_limited=bool(args["scope_limited"]) if args.get("scope_limited") is not None else module.scope_limited,
    )
    updated_catalog = catalog.replace_module(updated_module)
    updated_catalog.validate()
    store.set("catalog", updated_catalog.to_record())
    ctx.sync_composition_ui()
    return {"updated": True, "module": asdict(updated_module)}


def handle_comp_module_select(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    updated = replace(catalog, selected_module=module.id)
    updated.validate()
    store.set_records({"catalog": updated.to_record(), "active_session": module.id})
    ctx.sync_composition_ui()
    return {"selected_module": module.id, "module": asdict(module)}


def handle_comp_module_delete(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    if store is None:
        raise AppError("NOT_FOUND", "组合输入数据库尚未初始化。", mutated=False)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    if len(catalog.modules) <= 1:
        raise AppError("VALIDATION_ERROR", "至少必须保留一个组合输入模块。", mutated=False)
    if args.get("dry_run"):
        return {"dry_run": True, "would_delete": asdict(module)}
    ctx.require_user_confirmation(
        "comp.module.delete",
        args,
        impact_summary=f"将删除组合输入模块“{module.name}”（id={module.id}）",
        impact_details={"module": asdict(module)},
    )
    remaining = tuple(m for m in catalog.modules if m.id != module.id)
    new_selected = catalog.selected_module if catalog.selected_module != module.id else remaining[0].id
    updated = replace(catalog, modules=remaining, selected_module=new_selected)
    updated.validate()
    store.set_records({"catalog": updated.to_record(), "active_session": new_selected})
    ctx.sync_composition_ui()
    return {"deleted": True, "module_id": module.id, "selected_module": new_selected}


def handle_comp_group_list(ctx, args, warnings):
    records = read_composition_records(ctx.paths.composition_db, ("catalog",))
    catalog = Catalog.load(records.get("catalog"))
    items = []
    for g in catalog.groups:
        entry = asdict(g)
        entry["option_count"] = len(g.values())
        items.append(entry)
    return {"total": len(items), "items": items}


def handle_comp_group_get(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    catalog = _load_catalog(store)
    return asdict(_find_group(catalog, args.get("group")))


def handle_comp_group_create(ctx, args, warnings):
    name = str(args.get("name") or "").strip()
    if not name:
        raise AppError("VALIDATION_ERROR", "词组名称不能为空。", mutated=False)
    kind = str(args.get("kind") or "ordinary")
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    num_cfg = args.get("numeric") or {}
    numeric = Numeric(
        minimum=str(num_cfg.get("minimum", "")),
        maximum=str(num_cfg.get("maximum", "")),
        step=str(num_cfg.get("step", "")),
        unit=str(num_cfg.get("unit", "")),
    )
    group = Group(
        name=name,
        kind=kind,
        prefixes=tuple(args.get("prefixes") or ()),
        suffixes=tuple(args.get("suffixes") or ()),
        numeric=numeric,
    )
    updated = catalog.replace_group(group)
    updated.validate()
    store.set("catalog", updated.to_record())
    ctx.sync_composition_ui()
    return {"created": True, "group": asdict(group)}


def handle_comp_group_update(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    group = _find_group(catalog, args.get("group"))
    numeric = group.numeric
    if args.get("numeric") is not None:
        num_cfg = args["numeric"]
        numeric = Numeric(
            minimum=str(num_cfg.get("minimum", numeric.minimum)),
            maximum=str(num_cfg.get("maximum", numeric.maximum)),
            step=str(num_cfg.get("step", numeric.step)),
            unit=str(num_cfg.get("unit", numeric.unit)),
        )
    updated_group = replace(
        group,
        name=str(args["name"]).strip() if args.get("name") is not None else group.name,
        prefixes=tuple(args["prefixes"]) if args.get("prefixes") is not None else group.prefixes,
        suffixes=tuple(args["suffixes"]) if args.get("suffixes") is not None else group.suffixes,
        numeric=numeric,
    )
    updated_catalog = catalog.replace_group(updated_group)
    updated_catalog.validate()
    store.set("catalog", updated_catalog.to_record())
    ctx.sync_composition_ui()
    return {"updated": True, "group": asdict(updated_group)}


def handle_comp_group_delete(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    if store is None:
        raise AppError("NOT_FOUND", "组合输入数据库尚未初始化。", mutated=False)
    catalog = _load_catalog(store)
    group = _find_group(catalog, args.get("group"))
    if group.id == TIMESTAMP_ID:
        raise AppError("VALIDATION_ERROR", "内置时间戳词组不可删除。", mutated=False)
    if args.get("dry_run"):
        return {"dry_run": True, "would_delete": asdict(group)}
    ctx.require_user_confirmation(
        "comp.group.delete",
        args,
        impact_summary=f"将删除组合输入词组“{group.name}”（含 {len(group.options)} 个选项/分类）",
        impact_details={"group_id": group.id, "name": group.name, "option_count": len(group.options)},
    )
    updated = catalog.remove_group(group.id)
    updated.validate()
    store.set("catalog", updated.to_record())
    ctx.sync_composition_ui()
    return {"deleted": True, "group_id": group.id}


def handle_comp_option_add(ctx, args, warnings):
    text = str(args.get("text") or "").strip()
    if not text:
        raise AppError("VALIDATION_ERROR", "词汇/分类文本不能为空。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    group = _find_group(catalog, args.get("group"))
    is_category = bool(args.get("category", False))
    parent_id = _resolve_option_parent(group.options, args.get("parent"))
    option = Option(
        text=text,
        parent=parent_id,
        category=is_category,
        source=str(ctx.paths.composition_library) if (not is_category and group.kind == "ordinary") else "",
        definition=str(args.get("definition") or ""),
        criteria=str(args.get("criteria") or ""),
        explanation=str(args.get("explanation") or ""),
        counterexample=str(args.get("counterexample") or ""),
        pattern=str(args.get("pattern") or ""),
    )
    updated_group = replace(group, options=(*group.options, option))
    updated_catalog = catalog.replace_group(updated_group)
    updated_catalog.validate()
    records = {"catalog": updated_catalog.to_record()}
    if not is_category and group.kind == "ordinary" and args.get("publish_to_library", True):
        store.add_word(text, records)
        ctx.reload_libraries()
    else:
        store.set_records(records)
    ctx.sync_composition_ui()
    return {"added": True, "group_id": group.id, "option": asdict(option)}


def _resolve_option_parent(options_list, raw_parent):
    parent = str(raw_parent or "").strip()
    if not parent:
        return ""
    by_id = {opt.id: opt for opt in options_list}
    if parent in by_id:
        if not by_id[parent].category:
            raise AppError("VALIDATION_ERROR", f"父级选项 '{parent}' 不是分类节点。", mutated=False)
        return parent
    cat_matches = [opt for opt in options_list if opt.category and opt.text == parent]
    if len(cat_matches) == 1:
        return cat_matches[0].id
    if len(cat_matches) > 1:
        raise AppError(
            "INVALID_ARGUMENT",
            f"词组内存在多个同名分类“{parent}”，请改用分类 id 作为 parent。",
            mutated=False,
            details={"matches": [{"id": c.id, "text": c.text} for c in cat_matches]},
        )
    raise AppError("VALIDATION_ERROR", f"未找到父级分类：{parent}", mutated=False)


def _normalize_option_spec(raw_item, index):
    if isinstance(raw_item, str):
        text = raw_item.strip()
        if not text:
            raise AppError("VALIDATION_ERROR", f"第 {index} 项词汇文本不能为空。", mutated=False)
        return {"text": text}
    if isinstance(raw_item, dict):
        text = str(raw_item.get("text") or "").strip()
        if not text:
            raise AppError("VALIDATION_ERROR", f"第 {index} 项词汇/分类文本不能为空。", mutated=False)
        return raw_item
    raise AppError("INVALID_ARGUMENT", f"第 {index} 项 options 元素必须为字符串或对象。", mutated=False)


def _library_missing_words(library_path, words):
    if not words:
        return []
    path = Path(library_path)
    present = set()
    if path.is_file():
        current = path.read_bytes().decode("utf-8", errors="replace")
        present = {line.rstrip() for line in current.splitlines()}
    return [w for w in dict.fromkeys(words) if f"- {w}" not in present]


def handle_comp_option_update(ctx, args, warnings):
    option_id = str(args.get("option_id") or "").strip()
    if not option_id:
        raise AppError("INVALID_ARGUMENT", "option_id 不能为空。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    if store is None:
        raise AppError("NOT_FOUND", "组合输入数据库尚未初始化。", mutated=False)
    catalog = _load_catalog(store)
    group = _find_group(catalog, args.get("group"))
    target = next((o for o in group.options if o.id == option_id), None)
    if target is None:
        raise AppError("NOT_FOUND", f"词组“{group.name}”中未找到 option_id={option_id}。", mutated=False)

    new_text = str(args["text"]).strip() if args.get("text") is not None else target.text
    if not new_text:
        raise AppError("VALIDATION_ERROR", "词汇/分类文本不能为空。", mutated=False)
    new_category = bool(args["category"]) if args.get("category") is not None else target.category
    if args.get("parent") is not None:
        new_parent = _resolve_option_parent(group.options, args.get("parent"))
    else:
        new_parent = target.parent
    new_source = (
        str(ctx.paths.composition_library)
        if (not new_category and group.kind == "ordinary")
        else ""
    )
    updated_opt = replace(
        target,
        text=new_text,
        parent=new_parent,
        category=new_category,
        source=new_source,
        definition=str(args["definition"]) if args.get("definition") is not None else target.definition,
        criteria=str(args["criteria"]) if args.get("criteria") is not None else target.criteria,
        explanation=str(args["explanation"]) if args.get("explanation") is not None else target.explanation,
        counterexample=str(args["counterexample"]) if args.get("counterexample") is not None else target.counterexample,
        pattern=str(args["pattern"]) if args.get("pattern") is not None else target.pattern,
    )
    new_options = tuple(updated_opt if o.id == option_id else o for o in group.options)
    updated_catalog = catalog.replace_group(replace(group, options=new_options))
    updated_catalog.validate()
    records = {"catalog": updated_catalog.to_record()}
    should_publish = (
        not new_category
        and group.kind == "ordinary"
        and args.get("publish_to_library", True)
        and (new_text != target.text or target.category)
    )
    if should_publish:
        store.add_word(new_text, records)
        ctx.reload_libraries()
    else:
        store.set_records(records)
    ctx.sync_composition_ui()
    return {"updated": True, "group_id": group.id, "option": asdict(updated_opt)}


def handle_comp_option_batch_add(ctx, args, warnings):
    raw_options = args.get("options")
    if not isinstance(raw_options, list) or not raw_options:
        raise AppError("INVALID_ARGUMENT", "options 必须为非空列表（字符串或选项对象）。", mutated=False)

    dry_run = bool(args.get("dry_run", False))
    skip_duplicates = bool(args.get("skip_duplicates", False))
    publish_to_library = bool(args.get("publish_to_library", True))

    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=not dry_run)
    catalog = _load_catalog(store)
    group = _find_group(catalog, args.get("group"))

    working_options = list(group.options)
    existing_keys = {(o.parent, bool(o.category), o.text) for o in working_options}
    added_options = []
    skipped_items = []
    words_to_publish = []

    for idx, raw_item in enumerate(raw_options):
        spec = _normalize_option_spec(raw_item, idx)
        text = str(spec["text"]).strip()
        is_category = bool(spec.get("category", False))
        parent_id = _resolve_option_parent(working_options, spec.get("parent"))
        dedup_key = (parent_id, is_category, text)
        if skip_duplicates and dedup_key in existing_keys:
            skipped_items.append({"index": idx, "text": text, "parent": parent_id, "category": is_category})
            continue
        opt_id = str(spec.get("id") or "").strip() or new_id()
        option = Option(
            id=opt_id,
            text=text,
            parent=parent_id,
            category=is_category,
            source=str(ctx.paths.composition_library) if (not is_category and group.kind == "ordinary") else "",
            definition=str(spec.get("definition") or ""),
            criteria=str(spec.get("criteria") or ""),
            explanation=str(spec.get("explanation") or ""),
            counterexample=str(spec.get("counterexample") or ""),
            pattern=str(spec.get("pattern") or ""),
        )
        working_options.append(option)
        existing_keys.add(dedup_key)
        added_options.append(option)
        if not is_category and group.kind == "ordinary":
            words_to_publish.append(text)

    updated_group = replace(group, options=tuple(working_options))
    updated_catalog = catalog.replace_group(updated_group)
    updated_catalog.validate()

    unique_words = list(dict.fromkeys(words_to_publish))
    if dry_run:
        return {
            "dry_run": True,
            "group_id": group.id,
            "added_count": len(added_options),
            "skipped_count": len(skipped_items),
            "published_words_count": len(unique_words) if publish_to_library else 0,
            "options": [asdict(o) for o in added_options],
            "skipped": skipped_items,
        }

    records = {"catalog": updated_catalog.to_record()}
    published_count = 0
    if unique_words and publish_to_library:
        store.add_words(unique_words, records)
        ctx.reload_libraries()
        published_count = len(unique_words)
    elif added_options:
        store.set_records(records)
    if added_options:
        ctx.sync_composition_ui()

    return {
        "added": True,
        "group_id": group.id,
        "added_count": len(added_options),
        "skipped_count": len(skipped_items),
        "published_words_count": published_count,
        "options": [asdict(o) for o in added_options],
        "skipped": skipped_items,
    }


def handle_comp_catalog_apply(ctx, args, warnings):
    """Declaratively and idempotently apply groups, options, and modules in one atomic transaction."""
    manifest = args.get("manifest")
    if manifest is None:
        if any(k in args for k in ("groups", "modules", "selected_module")):
            manifest = {
                k: args[k]
                for k in ("groups", "modules", "selected_module")
                if k in args and args[k] is not None
            }
    if not isinstance(manifest, dict):
        raise AppError("INVALID_ARGUMENT", "manifest 必须为包含 groups / modules 的 JSON 对象。", mutated=False)

    groups_spec = manifest.get("groups")
    modules_spec = manifest.get("modules")
    if groups_spec is not None and not isinstance(groups_spec, list):
        raise AppError("INVALID_ARGUMENT", "manifest.groups 必须为列表。", mutated=False)
    if modules_spec is not None and not isinstance(modules_spec, list):
        raise AppError("INVALID_ARGUMENT", "manifest.modules 必须为列表。", mutated=False)
    if groups_spec is None and modules_spec is None and manifest.get("selected_module") is None:
        raise AppError("INVALID_ARGUMENT", "manifest 至少须包含 groups、modules 或 selected_module 之一。", mutated=False)

    dry_run = bool(args.get("dry_run", False))
    prune = bool(args.get("prune", False))
    publish_to_library = bool(args.get("publish_to_library", True))

    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    catalog = _load_catalog(store)

    existing_groups_by_id = {g.id: g for g in catalog.groups}
    existing_groups_by_name = {}
    for g in catalog.groups:
        existing_groups_by_name.setdefault(g.name, []).append(g)

    existing_modules_by_id = {m.id: m for m in catalog.modules}
    existing_modules_by_name = {}
    for m in catalog.modules:
        existing_modules_by_name.setdefault(m.name, []).append(m)

    # --- Pass 1: Resolve group identities & upsert options ---
    target_groups_map = {g.id: g for g in catalog.groups}
    target_group_order = [g.id for g in catalog.groups]
    declared_group_ids = set()
    pending_group_links = {}  # gid -> (raw_prefixes, raw_suffixes)

    diff_groups = []
    stats = {
        "groups_created": 0,
        "groups_updated": 0,
        "groups_deleted": 0,
        "options_created": 0,
        "options_updated": 0,
        "options_deleted": 0,
        "modules_created": 0,
        "modules_updated": 0,
        "modules_deleted": 0,
    }
    words_to_publish = []
    manifest_group_ref_by_name = {}

    for g_idx, g_spec in enumerate(groups_spec or ()):
        if not isinstance(g_spec, dict):
            raise AppError("INVALID_ARGUMENT", f"manifest.groups[{g_idx}] 必须为对象。", mutated=False)
        raw_id = str(g_spec.get("id") or "").strip()
        raw_name = str(g_spec.get("name") or "").strip()

        existing = None
        if raw_id and raw_id in existing_groups_by_id:
            existing = existing_groups_by_id[raw_id]
        elif not raw_id and raw_name:
            matches = existing_groups_by_name.get(raw_name, [])
            if len(matches) == 1:
                existing = matches[0]
            elif len(matches) > 1:
                raise AppError(
                    "INVALID_ARGUMENT",
                    f"存在多个同名词组“{raw_name}”，请在 manifest 中显式提供该词组的 id。",
                    mutated=False,
                    details={"matches": [{"id": x.id, "name": x.name} for x in matches]},
                )

        if existing is None and not raw_name:
            raise AppError("VALIDATION_ERROR", f"manifest.groups[{g_idx}] 新建词组时 name 不能为空。", mutated=False)

        gid = existing.id if existing is not None else (raw_id or new_id())
        if gid in declared_group_ids:
            raise AppError("VALIDATION_ERROR", f"manifest.groups 中存在重复词组标识：{gid}", mutated=False)
        declared_group_ids.add(gid)

        g_name = raw_name or existing.name
        g_kind = str(g_spec.get("kind") or (existing.kind if existing is not None else "ordinary"))
        manifest_group_ref_by_name.setdefault(g_name, []).append(gid)

        if "numeric" in g_spec and g_spec["numeric"] is not None:
            num_cfg = g_spec["numeric"]
            if not isinstance(num_cfg, dict):
                raise AppError("INVALID_ARGUMENT", f"词组“{g_name}”的 numeric 必须为对象。", mutated=False)
            base_num = existing.numeric if existing is not None else Numeric()
            numeric = Numeric(
                minimum=str(num_cfg.get("minimum", base_num.minimum)),
                maximum=str(num_cfg.get("maximum", base_num.maximum)),
                step=str(num_cfg.get("step", base_num.step)),
                unit=str(num_cfg.get("unit", base_num.unit)),
            )
        else:
            numeric = existing.numeric if existing is not None else Numeric()

        # Upsert options inside this group
        base_options = list(existing.options) if existing is not None else []
        opt_created = 0
        opt_updated = 0
        opt_deleted = 0

        if "options" in g_spec and g_spec["options"] is not None:
            if not isinstance(g_spec["options"], list):
                raise AppError("INVALID_ARGUMENT", f"词组“{g_name}”的 options 必须为列表。", mutated=False)
            working = list(base_options)
            by_id = {o.id: idx for idx, o in enumerate(working)}
            by_key = {(o.parent, bool(o.category), o.text): idx for idx, o in enumerate(working)}
            seen_opt_ids = set()

            for o_idx, raw_opt in enumerate(g_spec["options"]):
                o_spec = _normalize_option_spec(raw_opt, o_idx)
                o_text = str(o_spec["text"]).strip()
                o_cat = bool(o_spec.get("category", False))
                o_parent = _resolve_option_parent(working, o_spec.get("parent"))
                o_id = str(o_spec.get("id") or "").strip()

                match_idx = None
                if o_id and o_id in by_id:
                    match_idx = by_id[o_id]
                elif (o_parent, o_cat, o_text) in by_key:
                    match_idx = by_key[(o_parent, o_cat, o_text)]

                src_path = str(ctx.paths.composition_library) if (not o_cat and g_kind == "ordinary") else ""
                if match_idx is not None:
                    prev_opt = working[match_idx]
                    seen_opt_ids.add(prev_opt.id)
                    new_opt = replace(
                        prev_opt,
                        text=o_text,
                        parent=o_parent,
                        category=o_cat,
                        source=prev_opt.source or src_path if (not o_cat and g_kind == "ordinary") else "",
                        definition=str(o_spec["definition"]) if "definition" in o_spec else prev_opt.definition,
                        criteria=str(o_spec["criteria"]) if "criteria" in o_spec else prev_opt.criteria,
                        explanation=str(o_spec["explanation"]) if "explanation" in o_spec else prev_opt.explanation,
                        counterexample=str(o_spec["counterexample"]) if "counterexample" in o_spec else prev_opt.counterexample,
                        pattern=str(o_spec["pattern"]) if "pattern" in o_spec else prev_opt.pattern,
                    )
                    if new_opt != prev_opt:
                        working[match_idx] = new_opt
                        opt_updated += 1
                    if not o_cat and g_kind == "ordinary":
                        words_to_publish.append(new_opt.text)
                else:
                    created_opt = Option(
                        id=o_id or new_id(),
                        text=o_text,
                        parent=o_parent,
                        category=o_cat,
                        source=src_path,
                        definition=str(o_spec.get("definition") or ""),
                        criteria=str(o_spec.get("criteria") or ""),
                        explanation=str(o_spec.get("explanation") or ""),
                        counterexample=str(o_spec.get("counterexample") or ""),
                        pattern=str(o_spec.get("pattern") or ""),
                    )
                    idx_pos = len(working)
                    working.append(created_opt)
                    by_id[created_opt.id] = idx_pos
                    by_key[(o_parent, o_cat, o_text)] = idx_pos
                    seen_opt_ids.add(created_opt.id)
                    opt_created += 1
                    if not o_cat and g_kind == "ordinary":
                        words_to_publish.append(created_opt.text)

            if prune:
                pruned_working = [o for o in working if o.id in seen_opt_ids]
                opt_deleted = len(working) - len(pruned_working)
                working = pruned_working
            final_options = tuple(working)
        else:
            final_options = tuple(base_options)

        provisional_group = Group(
            id=gid,
            name=g_name,
            kind=g_kind,
            options=final_options,
            prefixes=existing.prefixes if existing is not None else (),
            suffixes=existing.suffixes if existing is not None else (),
            numeric=numeric,
        )
        target_groups_map[gid] = provisional_group
        if gid not in target_group_order:
            target_group_order.append(gid)
        pending_group_links[gid] = (
            g_spec.get("prefixes") if "prefixes" in g_spec else None,
            g_spec.get("suffixes") if "suffixes" in g_spec else None,
        )
        stats["options_created"] += opt_created
        stats["options_updated"] += opt_updated
        stats["options_deleted"] += opt_deleted
        diff_groups.append({
            "id": gid,
            "name": g_name,
            "action": "create" if existing is None else "pending_check",
            "options_created": opt_created,
            "options_updated": opt_updated,
            "options_deleted": opt_deleted,
        })

    # Optional group pruning (never remove built-in timestamp group)
    pruned_group_ids = set()
    if prune and groups_spec is not None:
        for gid in list(target_group_order):
            if gid not in declared_group_ids and gid != TIMESTAMP_ID:
                pruned_group_ids.add(gid)
                removed_g = target_groups_map.pop(gid)
                target_group_order.remove(gid)
                stats["groups_deleted"] += 1
                diff_groups.append({"id": gid, "name": removed_g.name, "action": "delete"})

    # Helper to resolve group ID or unique name against the target catalog
    target_name_to_ids = {}
    for gid in target_group_order:
        g = target_groups_map[gid]
        target_name_to_ids.setdefault(g.name, []).append(gid)

    def _resolve_group_ref(ref, context_label):
        token = str(ref or "").strip()
        if not token:
            raise AppError("VALIDATION_ERROR", f"{context_label} 包含空的词组引用。", mutated=False)
        if token in target_groups_map:
            return token
        matches = target_name_to_ids.get(token, [])
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise AppError(
                "INVALID_ARGUMENT",
                f"{context_label} 引用的词组名“{token}”不唯一，请改用词组 id。",
                mutated=False,
                details={"matches": matches},
            )
        raise AppError("VALIDATION_ERROR", f"{context_label} 引用的词组不存在：{token}", mutated=False)

    # --- Pass 2: Resolve prefixes/suffixes on groups ---
    for gid in target_group_order:
        g = target_groups_map[gid]
        raw_pre, raw_suf = pending_group_links.get(gid, (None, None))
        new_pre = (
            tuple(_resolve_group_ref(r, f"词组“{g.name}”的 prefixes") for r in raw_pre)
            if raw_pre is not None
            else tuple(p for p in g.prefixes if p in target_groups_map)
        )
        new_suf = (
            tuple(_resolve_group_ref(r, f"词组“{g.name}”的 suffixes") for r in raw_suf)
            if raw_suf is not None
            else tuple(s for s in g.suffixes if s in target_groups_map)
        )
        target_groups_map[gid] = replace(g, prefixes=new_pre, suffixes=new_suf)

    # Finalize group diff actions (create vs update vs unchanged)
    final_diff_groups = []
    for item in diff_groups:
        gid = item["id"]
        if item["action"] == "create":
            stats["groups_created"] += 1
            final_diff_groups.append(item)
        elif item["action"] == "delete":
            final_diff_groups.append(item)
        else:
            prev_g = existing_groups_by_id[gid]
            curr_g = target_groups_map[gid]
            if curr_g != prev_g:
                stats["groups_updated"] += 1
                item["action"] = "update"
                final_diff_groups.append(item)
            else:
                item["action"] = "unchanged"
                final_diff_groups.append(item)

    # --- Pass 3: Resolve modules ---
    target_modules_map = {
        m.id: replace(m, groups=tuple(g for g in m.groups if g in target_groups_map))
        for m in catalog.modules
    }
    target_module_order = [m.id for m in catalog.modules]
    declared_module_ids = set()
    diff_modules = []
    explicit_selected_from_module = None

    for m_idx, m_spec in enumerate(modules_spec or ()):
        if not isinstance(m_spec, dict):
            raise AppError("INVALID_ARGUMENT", f"manifest.modules[{m_idx}] 必须为对象。", mutated=False)
        raw_id = str(m_spec.get("id") or "").strip()
        raw_name = str(m_spec.get("name") or "").strip()

        existing = None
        if raw_id and raw_id in existing_modules_by_id:
            existing = existing_modules_by_id[raw_id]
        elif not raw_id and raw_name:
            matches = existing_modules_by_name.get(raw_name, [])
            if len(matches) == 1:
                existing = matches[0]
            elif len(matches) > 1:
                raise AppError(
                    "INVALID_ARGUMENT",
                    f"存在多个同名模块“{raw_name}”，请在 manifest 中显式提供该模块的 id。",
                    mutated=False,
                    details={"matches": [{"id": x.id, "name": x.name} for x in matches]},
                )

        if existing is None and not raw_name:
            raise AppError("VALIDATION_ERROR", f"manifest.modules[{m_idx}] 新建模块时 name 不能为空。", mutated=False)

        mid = existing.id if existing is not None else (raw_id or new_id())
        if mid in declared_module_ids:
            raise AppError("VALIDATION_ERROR", f"manifest.modules 中存在重复模块标识：{mid}", mutated=False)
        declared_module_ids.add(mid)

        m_name = raw_name or existing.name
        if "groups" in m_spec and m_spec["groups"] is not None:
            if not isinstance(m_spec["groups"], list):
                raise AppError("INVALID_ARGUMENT", f"模块“{m_name}”的 groups 必须为列表。", mutated=False)
            m_groups = tuple(_resolve_group_ref(r, f"模块“{m_name}”的 groups") for r in m_spec["groups"])
        else:
            m_groups = target_modules_map[mid].groups if mid in target_modules_map else ()

        base_m = existing if existing is not None else Module(name=m_name, id=mid)
        updated_m = replace(
            base_m,
            id=mid,
            name=m_name,
            groups=m_groups,
            shortcut=str(m_spec["shortcut"]) if m_spec.get("shortcut") is not None else base_m.shortcut,
            show_observations=bool(m_spec["show_observations"]) if m_spec.get("show_observations") is not None else base_m.show_observations,
            scope_limited=bool(m_spec["scope_limited"]) if m_spec.get("scope_limited") is not None else base_m.scope_limited,
        )
        target_modules_map[mid] = updated_m
        if mid not in target_module_order:
            target_module_order.append(mid)
        if m_spec.get("select"):
            explicit_selected_from_module = mid

        if existing is None:
            stats["modules_created"] += 1
            diff_modules.append({"id": mid, "name": m_name, "action": "create"})
        elif updated_m != existing:
            stats["modules_updated"] += 1
            diff_modules.append({"id": mid, "name": m_name, "action": "update"})
        else:
            diff_modules.append({"id": mid, "name": m_name, "action": "unchanged"})

    if prune and modules_spec is not None:
        for mid in list(target_module_order):
            if mid not in declared_module_ids:
                removed_m = target_modules_map.pop(mid)
                target_module_order.remove(mid)
                stats["modules_deleted"] += 1
                diff_modules.append({"id": mid, "name": removed_m.name, "action": "delete"})
        if not target_module_order:
            raise AppError("VALIDATION_ERROR", "至少必须保留一个组合输入模块。", mutated=False)

    # Resolve selected_module
    selected_module = catalog.selected_module
    if manifest.get("selected_module") is not None:
        sel_ref = str(manifest["selected_module"]).strip()
        if sel_ref in target_modules_map:
            selected_module = sel_ref
        else:
            m_matches = [m.id for m in target_modules_map.values() if m.name == sel_ref]
            if len(m_matches) == 1:
                selected_module = m_matches[0]
            else:
                raise AppError("VALIDATION_ERROR", f"selected_module 无法唯一解析：{sel_ref}", mutated=False)
    elif explicit_selected_from_module is not None:
        selected_module = explicit_selected_from_module
    elif selected_module not in target_modules_map:
        selected_module = target_module_order[0]

    updated_catalog = Catalog(
        groups=tuple(target_groups_map[gid] for gid in target_group_order),
        modules=tuple(target_modules_map[mid] for mid in target_module_order),
        selected_module=selected_module,
    )
    # Full validation BEFORE touching SQLite or library file (atomic rollback guarantee)
    updated_catalog.validate()

    catalog_changed = updated_catalog.to_record() != catalog.to_record()
    missing_words = _library_missing_words(ctx.paths.composition_library, words_to_publish) if publish_to_library else []
    has_changes = bool(catalog_changed or missing_words or store is None)
    selected_changed = selected_module != catalog.selected_module

    summary = {
        **stats,
        "selected_module": selected_module,
        "selected_module_changed": selected_changed,
        "words_to_publish": len(missing_words),
    }
    group_ids_out = {g.name: g.id for g in updated_catalog.groups}
    module_ids_out = {m.name: m.id for m in updated_catalog.modules}

    if dry_run:
        return {
            "dry_run": True,
            "has_changes": has_changes,
            "prune": prune,
            "summary": summary,
            "diff": {"groups": final_diff_groups, "modules": diff_modules},
            "group_ids": group_ids_out,
            "module_ids": module_ids_out,
        }

    deletions = stats["groups_deleted"] + stats["options_deleted"] + stats["modules_deleted"]
    if prune and deletions > 0:
        ctx.require_user_confirmation(
            "comp.catalog.apply",
            args,
            impact_summary=(
                f"声明式应用（prune=true）将删除 {stats['groups_deleted']} 个词组、"
                f"{stats['options_deleted']} 个选项、{stats['modules_deleted']} 个模块"
            ),
            impact_details={"summary": summary, "diff": {"groups": final_diff_groups, "modules": diff_modules}},
        )

    if not has_changes:
        return {
            "applied": True,
            "has_changes": False,
            "summary": summary,
            "diff": {"groups": final_diff_groups, "modules": diff_modules},
            "group_ids": group_ids_out,
            "module_ids": module_ids_out,
        }

    store = ctx.get_composition_store(create=True)
    records = {"catalog": updated_catalog.to_record()}
    if selected_changed:
        records["active_session"] = selected_module

    if missing_words and publish_to_library:
        store.add_words(missing_words, records)
        ctx.reload_libraries()
    else:
        store.set_records(records)
    ctx.sync_composition_ui()

    return {
        "applied": True,
        "has_changes": True,
        "summary": summary,
        "diff": {"groups": final_diff_groups, "modules": diff_modules},
        "group_ids": group_ids_out,
        "module_ids": module_ids_out,
    }


def handle_comp_option_delete(ctx, args, warnings):
    option_id = str(args.get("option_id") or "").strip()
    if not option_id:
        raise AppError("INVALID_ARGUMENT", "option_id 不能为空。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    if store is None:
        raise AppError("NOT_FOUND", "组合输入数据库尚未初始化。", mutated=False)
    catalog = _load_catalog(store)
    group = _find_group(catalog, args.get("group"))
    target = next((o for o in group.options if o.id == option_id), None)
    if target is None:
        raise AppError("NOT_FOUND", f"词组“{group.name}”中未找到 option_id={option_id}。", mutated=False)
    if args.get("dry_run"):
        return {"dry_run": True, "would_delete": asdict(target)}
    ctx.require_user_confirmation(
        "comp.option.delete",
        args,
        impact_summary=f"将从词组“{group.name}”中删除选项“{target.text}”",
        impact_details={"group_id": group.id, "option": asdict(target)},
    )
    remaining = tuple(o for o in group.options if o.id != option_id and o.parent != option_id)
    updated_catalog = catalog.replace_group(replace(group, options=remaining))
    updated_catalog.validate()
    store.set("catalog", updated_catalog.to_record())
    ctx.sync_composition_ui()
    return {"deleted": True, "group_id": group.id, "option_id": option_id}


def handle_comp_doc_get(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    if store is None:
        return {"module_id": module.id, **_serialize_document(0, Document(), 0, 0, ())}
    revision, doc, anchor, cursor, spans = store.load_draft_with_candidates(module.id)
    return {"module_id": module.id, **_serialize_document(revision, doc, anchor, cursor, spans)}


def _save_doc_with_revision_check(ctx, store, module_id, expected_revision, current_revision, new_doc, anchor, cursor, spans=()):
    if expected_revision is not None and int(expected_revision) != int(current_revision):
        raise AppError(
            "REVISION_CONFLICT",
            f"模块草稿版本冲突：期望 {expected_revision}，当前为 {current_revision}。",
            retryable=True,
            mutated=False,
            details={"expected_revision": int(expected_revision), "current_revision": int(current_revision)},
        )
    new_rev = int(current_revision) + 1
    saved = store.save_draft(module_id, new_rev, new_doc, anchor, cursor, candidate_spans=spans)
    if not saved:
        raise AppError("REVISION_CONFLICT", "草稿在保存期间已被其他操作更新。", retryable=True, mutated=False)
    ctx.sync_composition_ui()
    return new_rev


def handle_comp_doc_set(ctx, args, warnings):
    if args.get("text") is None:
        raise AppError("INVALID_ARGUMENT", "text 不能为空。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    rev, _, _, _, _ = store.load_draft_with_candidates(module.id)
    doc = Document.from_raw(str(args["text"]))
    if args.get("auto_recognize", False):
        candidates = Recognizer(catalog).scan(doc, structured=True)
        doc = attach_certain(doc, candidates, plain_words=_plain_word_set(ctx))
    cursor = min(int(args.get("cursor", len(doc.text))), len(doc.text))
    new_rev = _save_doc_with_revision_check(ctx, store, module.id, args.get("expected_revision"), rev, doc, cursor, cursor)
    return {"module_id": module.id, "revision": new_rev, "length": len(doc.text), "token_count": len(doc.tokens)}


def handle_comp_doc_splice(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    rev, doc, _, _, spans = store.load_draft_with_candidates(module.id)
    start = int(args.get("start", len(doc.text)))
    end = int(args.get("end", start))
    text = str(args.get("text", ""))
    updated = doc.splice(start, end, text)
    pos = start + len(Document.from_raw(text).text)
    new_rev = _save_doc_with_revision_check(ctx, store, module.id, args.get("expected_revision"), rev, updated, pos, pos, spans)
    return {"module_id": module.id, "revision": new_rev, "text": updated.text}


def _choice_from_dict(raw):
    if isinstance(raw, str):
        return Choice(text=raw)
    if isinstance(raw, dict):
        return Choice(
            text=str(raw.get("text", "")),
            group_id=str(raw.get("group_id", "")),
            option_id=str(raw.get("option_id", "")),
        )
    raise AppError("VALIDATION_ERROR", "组合词词元格式无效。", mutated=False)


def handle_comp_doc_insert_token(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    rev, doc, _, cursor, spans = store.load_draft_with_candidates(module.id)

    main = _choice_from_dict(args.get("main"))
    if not main.text:
        raise AppError("VALIDATION_ERROR", "组合词主词（main.text）不能为空。", mutated=False)
    prefixes = tuple(_choice_from_dict(item) for item in (args.get("prefixes") or ()))
    suffixes = tuple(_choice_from_dict(item) for item in (args.get("suffixes") or ()))
    position = int(args["position"]) if args.get("position") is not None else cursor
    if not 0 <= position <= len(doc.text):
        raise AppError("INVALID_ARGUMENT", "position 超出正文范围。", mutated=False)

    provisional = Token(position, position, "", main, prefixes, suffixes)
    literal = provisional.render()
    token = replace(provisional, end=position + len(literal), literal=literal)
    updated = doc.splice(position, position, literal, tokens=(token,))
    updated.validate()
    new_rev = _save_doc_with_revision_check(ctx, store, module.id, args.get("expected_revision"), rev, updated, token.end, token.end, spans)
    return {"module_id": module.id, "revision": new_rev, "token": asdict(token), "text": updated.text}


def handle_comp_doc_update_token(ctx, args, warnings):
    token_id = str(args.get("token_id") or "").strip()
    if not token_id:
        raise AppError("INVALID_ARGUMENT", "token_id 不能为空。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    rev, doc, anchor, cursor, spans = store.load_draft_with_candidates(module.id)
    existing = next((t for t in doc.tokens if t.id == token_id), None)
    if existing is None:
        raise AppError("NOT_FOUND", f"未找到 token_id={token_id}。", mutated=False)

    new_main = _choice_from_dict(args["main"]) if args.get("main") is not None else existing.main
    new_prefixes = tuple(_choice_from_dict(x) for x in args["prefixes"]) if args.get("prefixes") is not None else existing.prefixes
    new_suffixes = tuple(_choice_from_dict(x) for x in args["suffixes"]) if args.get("suffixes") is not None else existing.suffixes
    modified = replace(existing, main=new_main, prefixes=new_prefixes, suffixes=new_suffixes)
    updated = doc.replace_token(modified)
    new_token = next(t for t in updated.tokens if t.id == token_id)
    new_rev = _save_doc_with_revision_check(
        ctx, store, module.id, args.get("expected_revision"), rev, updated,
        min(anchor, len(updated.text)), min(cursor, len(updated.text)), spans
    )
    return {"module_id": module.id, "revision": new_rev, "token": asdict(new_token), "text": updated.text}


def _compose_choice_from_spec(raw, catalog, *, role_label="token"):
    """Validate and convert a raw choice spec (str or dict) into a native Choice."""
    if isinstance(raw, str):
        txt = raw.strip()
        if not txt or any(c in txt for c in "\r\n\u2029"):
            raise AppError("VALIDATION_ERROR", f"{role_label} 文本须为非空单行。", mutated=False)
        return Choice(text=txt)
    if isinstance(raw, dict):
        gid = str(raw.get("group_id") or "").strip()
        oid = str(raw.get("option_id") or "").strip()
        txt = str(raw.get("text") if raw.get("text") is not None else raw.get("value", "")).strip()
        if any(c in txt for c in "\r\n\u2029"):
            raise AppError("VALIDATION_ERROR", f"{role_label} 文本须为单行。", mutated=False)
        if gid and catalog is not None:
            grp = catalog.group(gid)
            if grp is None:
                raise AppError("VALIDATION_ERROR", f"未找到词组：{gid}", mutated=False)
            if grp.kind in ("number", "numeric"):
                # Use QuickKV native Decimal Numeric validator/formatter
                unit = grp.numeric.unit or ""
                raw_num = txt[:-len(unit)].strip() if (unit and txt.endswith(unit)) else txt
                try:
                    formatted = grp.numeric.format_value(raw_num)
                except ValueError as exc:
                    raise AppError("VALIDATION_ERROR", f"数值不符合词组 {grp.name} 约束：{exc}", mutated=False)
                return Choice(text=formatted, group_id=gid, option_id=oid)
            if oid:
                opt = next((o for o in grp.options if o.id == oid), None)
                if opt is None:
                    raise AppError("VALIDATION_ERROR", f"词组 {grp.name} 中未找到选项：{oid}", mutated=False)
                if opt.category:
                    raise AppError("VALIDATION_ERROR", f"分类节点不能作为普通词条选择：{opt.text}", mutated=False)
                return Choice(text=txt or opt.value(), group_id=gid, option_id=oid)
        if not txt:
            raise AppError("VALIDATION_ERROR", f"{role_label} 文本不能为空。", mutated=False)
        return Choice(text=txt, group_id=gid, option_id=oid)
    raise AppError("VALIDATION_ERROR", f"{role_label} 格式无效。", mutated=False)


def _compose_token_spec(spec, catalog, *, field_path=""):
    """Render one structured token (main + prefixes + suffixes) using native Token.render()."""
    if isinstance(spec, str):
        choice = _compose_choice_from_spec(spec, catalog, role_label=field_path or "value")
        return choice.text, None
    if isinstance(spec, dict) and ("main" in spec or "prefixes" in spec or "suffixes" in spec):
        main_raw = spec.get("main")
        if main_raw is None or (isinstance(main_raw, str) and not main_raw.strip()):
            raise AppError("VALIDATION_ERROR", f"{field_path or 'token'} 缺少有效的 main。", mutated=False)
        main = _compose_choice_from_spec(main_raw, catalog, role_label=f"{field_path}.main")
        prefixes = tuple(
            _compose_choice_from_spec(p, catalog, role_label=f"{field_path}.prefixes[{i}]")
            for i, p in enumerate(spec.get("prefixes") or ())
        )
        suffixes = tuple(
            _compose_choice_from_spec(s, catalog, role_label=f"{field_path}.suffixes[{i}]")
            for i, s in enumerate(spec.get("suffixes") or ())
        )
        tok = Token(0, 0, "", main, prefixes, suffixes)
        literal = tok.render()
        if prefixes and catalog is not None and main.group_id:
            grp = catalog.group(main.group_id)
            if grp is not None and grp.prefixes:
                if not is_modifier_order_canonical(prefixes, grp.prefixes):
                    pass  # Reported explicitly by recognizer verification below
        meta = {
            "path": field_path,
            "literal": literal,
            "main": asdict(main),
            "prefixes": [asdict(p) for p in prefixes],
            "suffixes": [asdict(s) for s in suffixes],
            "has_roles": bool(
                prefixes or suffixes
                or main.group_id or any(p.group_id for p in prefixes) or any(s.group_id for s in suffixes)
            ),
        }
        return literal, meta
    choice = _compose_choice_from_spec(spec, catalog, role_label=field_path or "choice")
    meta = (
        {
            "path": field_path,
            "literal": choice.text,
            "main": asdict(choice),
            "prefixes": [],
            "suffixes": [],
            "has_roles": True,
        }
        if (choice.group_id or choice.option_id)
        else None
    )
    return choice.text, meta


def _compose_node_lines(node, catalog, *, depth=0, indent_unit="  ", separator="：", field_separator=" ", path_prefix="nodes[0]"):
    if not isinstance(node, dict):
        raise AppError("VALIDATION_ERROR", f"{path_prefix} 必须为对象。", mutated=False)
    allowed_keys = {
        "time_prefix", "main", "prefixes", "suffixes", "fields",
        "note", "children", "event_id",
    }
    unknown = sorted(set(node.keys()) - allowed_keys)
    if unknown:
        raise AppError("VALIDATION_ERROR", f"{path_prefix} 包含未支持字段：{', '.join(unknown)}", mutated=False)

    indent = indent_unit * depth
    expected_tokens = []
    head_parts = []

    def track(meta, start):
        if meta is not None:
            expected_tokens.append({**meta, "line_offset": 0, "column": start})
    tp = str(node.get("time_prefix") or "").strip()
    if tp:
        if any(c in tp for c in "\r\n\u2029"):
            raise AppError("VALIDATION_ERROR", f"{path_prefix}.time_prefix 须为单行。", mutated=False)
        head_parts.append(tp)

    main = node.get("main")
    if isinstance(main, dict) or isinstance(main, str) and main.strip():
        tok_lit, tok_meta = _compose_token_spec(
            {"main": node.get("main"), "prefixes": node.get("prefixes") or (), "suffixes": node.get("suffixes") or ()},
            catalog,
            field_path=f"{path_prefix}.head",
        )
        track(tok_meta, len(indent) + 2 + (len(tp) + 1 if tp else 0))
        head_parts.append(tok_lit)
    elif node.get("prefixes") or node.get("suffixes"):
        raise AppError("VALIDATION_ERROR", f"{path_prefix} 指定了 prefixes/suffixes 但缺少 main。", mutated=False)

    raw_fields = node.get("fields") or []
    field_items = []
    if isinstance(raw_fields, dict):
        for k, v in raw_fields.items():
            vals = v if isinstance(v, list) else ([v] if v is not None else [])
            field_items.append((k, vals))
    elif isinstance(raw_fields, list):
        for fidx, fobj in enumerate(raw_fields):
            if not isinstance(fobj, dict) or "key" not in fobj:
                raise AppError("VALIDATION_ERROR", f"{path_prefix}.fields[{fidx}] 必须包含 key。", mutated=False)
            vals = fobj.get("values")
            if vals is None:
                vals = [fobj["value"]] if "value" in fobj and fobj["value"] is not None else []
            elif not isinstance(vals, list):
                vals = [vals]
            field_items.append((fobj["key"], vals))
    else:
        raise AppError("VALIDATION_ERROR", f"{path_prefix}.fields 必须为对象或有序数组。", mutated=False)

    kv_parts = []
    for fidx, (k_spec, v_list) in enumerate(field_items):
        k_lit, k_meta = _compose_token_spec(k_spec, catalog, field_path=f"{path_prefix}.fields[{fidx}].key")
        rendered_vals = []
        value_tokens = []
        for vidx, v_spec in enumerate(v_list):
            if v_spec is None:
                continue
            if isinstance(v_spec, bool):
                rendered_vals.append("是" if v_spec else "否")
                continue
            if isinstance(v_spec, (int, float)):
                rendered_vals.append(str(v_spec))
                continue
            v_lit, v_meta = _compose_token_spec(v_spec, catalog, field_path=f"{path_prefix}.fields[{fidx}].values[{vidx}]")
            if v_lit:
                value_tokens.append((len("、".join(rendered_vals)) + bool(rendered_vals), v_meta))
                rendered_vals.append(v_lit)
        if rendered_vals:
            column = len(indent) + 2
            if head_parts:
                column += len(" ".join(head_parts)) + 1
            if kv_parts:
                column += len(field_separator.join(kv_parts)) + len(field_separator)
            track(k_meta, column)
            for offset, meta in value_tokens:
                track(meta, column + len(k_lit) + len(separator) + offset)
            # Native QuickKV & lindy-engine multi-value delimiter: Chinese enumeration comma `、`
            kv_parts.append(f"{k_lit}{separator}{'、'.join(rendered_vals)}")

    note = str(node.get("note") or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
    if note:
        kv_parts.append(f"说明{separator}{note}")

    chunks = []
    if head_parts:
        chunks.append(" ".join(head_parts))
    if kv_parts:
        chunks.append(field_separator.join(kv_parts))
    lines = []
    if chunks:
        lines.append(f"{indent}- " + " ".join(chunks))
    elif node.get("children"):
        lines.append(f"{indent}- 记录")

    eid = str(node.get("event_id") or "").strip()
    if eid:
        lines.append(f"{indent}  lindy-event-id:: {eid}")

    for cidx, child in enumerate(node.get("children") or ()):
        c_lines, c_tokens = _compose_node_lines(
            child, catalog, depth=depth + 1, indent_unit=indent_unit, separator=separator,
            field_separator=field_separator, path_prefix=f"{path_prefix}.children[{cidx}]",
        )
        expected_tokens.extend({**meta, "line_offset": meta["line_offset"] + len(lines)} for meta in c_tokens)
        lines.extend(c_lines)
    return lines, expected_tokens


def handle_comp_compose(ctx, args, warnings):
    """Pure read-only, zero-side-effect structured composition renderer + Recognizer round-trip verifier.

    NEVER calls `flush_composition_ui()`, NEVER creates or modifies draft stores,
    NEVER touches clipboard or GUI state.
    """
    records = read_composition_records(ctx.paths.composition_db, ("catalog",))
    catalog = Catalog.load(records["catalog"]) if "catalog" in records else None
    strict_prefix_order = bool(args.get("strict_prefix_order", True))
    indent_unit = str(args.get("indent") or "  ")
    separator = str(args.get("separator") or "：")
    field_separator = str(args.get("field_separator") or " ")
    if field_separator not in (" ", "，", ",", "；", ";"):
        raise AppError("VALIDATION_ERROR", "不支持的组合字段分隔符。", mutated=False)

    raw_items = args.get("items")
    if raw_items is None:
        if "nodes" in args:
            raw_items = [{"id": args.get("id", "item-0"), "nodes": args["nodes"]}]
        else:
            raise AppError("INVALID_ARGUMENT", "comp.compose 需要 items 数组或 nodes 数组。", mutated=False)
    if not isinstance(raw_items, list) or not raw_items:
        raise AppError("INVALID_ARGUMENT", "comp.compose 的 items 必须为非空数组。", mutated=False)

    module_id = str(args.get("module_id") or "")
    if module_id:
        module = _find_module(catalog or Catalog.defaults(), module_id)
        if catalog is not None and module.scope_limited:
            group_ids = set(module.groups) | {TIMESTAMP_ID}
            for group in catalog.groups:
                if group.id in module.groups:
                    group_ids.update((*group.prefixes, *group.suffixes))
            catalog = replace(catalog, groups=tuple(group for group in catalog.groups if group.id in group_ids))
    recognizer = Recognizer(catalog) if catalog is not None else None
    plain_words = _plain_word_set(ctx) if catalog is not None and ctx.word_manager is not None else set()

    out_items = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict) or not isinstance(item.get("nodes"), list) or not item["nodes"]:
            raise AppError("INVALID_ARGUMENT", f"items[{idx}] 必须为包含非空 nodes 数组的对象。", mutated=False)
        item_id = item.get("id", f"item-{idx}")
        all_lines = []
        all_expected = []
        for nidx, node in enumerate(item["nodes"]):
            n_lines, n_tokens = _compose_node_lines(
                node, catalog, depth=0, indent_unit=indent_unit, separator=separator,
                field_separator=field_separator, path_prefix=f"items[{idx}].nodes[{nidx}]",
            )
            all_expected.extend({**meta, "line_offset": meta["line_offset"] + len(all_lines)} for meta in n_tokens)
            all_lines.extend(n_lines)
        markdown = "\n".join(all_lines)

        token_checks = []
        recovered = ambiguous = unresolved = render_only = missing = 0
        plain_needs_review_count = 0
        if recognizer is not None and catalog is not None:
            doc = Document.from_raw(markdown)
            rec_res = _recognize_document(
                doc, recognizer, catalog, plain_words,
                structured=True, strict_prefix_order=strict_prefix_order,
                kv_only=False, ignore_markdown=False, summary_only=False,
            )
            plain_needs_review_count = int(rec_res.get("needs_confirmation_count", 0))
            attached = {(tok["start"], tok["end"]): tok for tok in rec_res.get("auto_attached_tokens", [])}
            needs = {(cand["start"], cand["end"]) for cand in rec_res.get("needs_confirmation", [])}
            line_starts = [0]
            for line in all_lines:
                line_starts.append(line_starts[-1] + len(line) + 1)

            def matches_roles(expected, actual):
                for role in ("main", "prefixes", "suffixes"):
                    exp_choices = [expected[role]] if role == "main" else expected[role]
                    actual_choices = [actual[role]] if role == "main" else actual[role]
                    if len(exp_choices) != len(actual_choices):
                        return False
                    for exp, got in zip(exp_choices, actual_choices):
                        if exp["text"] != got["text"] or any(
                            exp[key] and exp[key] != got[key] for key in ("group_id", "option_id")
                        ):
                            return False
                return True

            for exp in all_expected:
                lit = exp["literal"]
                start = line_starts[exp["line_offset"]] + exp["column"]
                span = (start, start + len(lit))
                matched = attached.get(span)
                if not exp["has_roles"]:
                    render_only += 1
                    token_checks.append({"path": exp["path"], "literal": lit, "status": "render_only"})
                elif matched and matches_roles(exp, matched):
                    canon = bool(matched.get("prefix_order_canonical", True))
                    if strict_prefix_order and not canon:
                        ambiguous += 1
                        token_checks.append({"path": exp["path"], "literal": lit, "status": "ambiguous", "reason": "non_canonical_prefix_order"})
                    else:
                        recovered += 1
                        token_checks.append({"path": exp["path"], "literal": lit, "status": "recovered", "prefix_order_canonical": canon})
                elif matched:
                    unresolved += 1
                    token_checks.append({"path": exp["path"], "literal": lit, "status": "unresolved", "reason": "role_identity_mismatch"})
                elif span in needs:
                    ambiguous += 1
                    token_checks.append({"path": exp["path"], "literal": lit, "status": "ambiguous", "reason": "needs_confirmation"})
                else:
                    unresolved += 1
                    token_checks.append({"path": exp["path"], "literal": lit, "status": "unresolved"})
        else:
            for exp in all_expected:
                render_only += 1
                token_checks.append({"path": exp["path"], "literal": exp["literal"], "status": "render_only"})

        expected_count = len(all_expected)
        missing = max(0, expected_count - (recovered + ambiguous + unresolved + render_only))
        role_expected_count = sum(1 for exp in all_expected if exp.get("has_roles"))
        if unresolved > 0 or missing > 0:
            status = "blocked"
            role_verification = "failed"
        elif ambiguous > 0:
            status = "warning"
            role_verification = "partial_or_ambiguous"
        elif catalog is None:
            status = "render_only"
            role_verification = "not_run_no_catalog"
        elif expected_count == 0 or role_expected_count == 0:
            # NEVER report `verified` when zero role-bearing tokens were checked!
            status = "plain_rendered"
            role_verification = "not_applicable_plain_fields"
        elif recovered == role_expected_count:
            status = "verified"
            role_verification = "passed"
        else:
            status = "warning"
            role_verification = "partial_coverage"

        out_items.append({
            "id": item_id,
            "status": status,
            "role_verification": role_verification,
            "markdown": markdown,
            "lines": all_lines,
            "expected_tokens": all_expected,
            "verification": {
                "expected_count": expected_count,
                "role_expected_count": role_expected_count,
                "verified_count": recovered,
                "recovered_count": recovered,
                "ambiguous_count": ambiguous,
                "unresolved_count": unresolved,
                "render_only_count": render_only,
                "missing_count": missing,
                "plain_needs_review_count": plain_needs_review_count,
                "tokens": token_checks,
            },
        })

    return {
        "protocol_version": 1,
        "strict_prefix_order": strict_prefix_order,
        "catalog_available": catalog is not None,
        "items": out_items,
    }


def handle_comp_doc_render(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    doc = store.load_draft(module.id)[1] if store is not None else Document()
    text = clean_template_output(doc) if args.get("clean_template", True) else doc.raw
    transcribed = False
    if args.get("apply_transcription", True) and ctx.settings.transcription_enabled and ctx.settings.transcription_rules:
        out = transcribe(text, ctx.settings.transcription_rules)
        transcribed = out != text
        text = out
    return {"module_id": module.id, "text": text, "transcribed": transcribed}


def handle_comp_snippet_list(ctx, args, warnings):
    records = read_composition_records(ctx.paths.composition_db, ("templates", "catalog"))
    templates = records.get("templates", {})
    catalog = Catalog.load(records.get("catalog"))
    module_filter = args.get("module")
    query = str(args.get("query") or "").strip().casefold()
    snippet_id = args.get("id")
    items = []
    for tid, payload in templates.items():
        module_id = payload.get("module", "")
        if (snippet_id and tid != snippet_id) or (module_filter and module_id != module_filter):
            continue
        module = next((item for item in catalog.modules if item.id == module_id), None)
        frag = Document.load(payload["fragment"])
        name = payload.get("name", "")
        if query and query not in " ".join((name, module.name if module else "", frag.text)).casefold():
            continue
        item = {"id": tid, "name": name, "module": module_id, "token_count": len(frag.tokens)}
        if snippet_id:
            item["text"] = frag.text
            item["tokens"] = [_serialize_attached_token(token, catalog) for token in frag.tokens]
            group_ids = set(module.groups if module else ())
            chosen_options = set()
            for token in frag.tokens:
                for choice in (*token.prefixes, token.main, *token.suffixes):
                    group_ids.add(choice.group_id)
                    chosen_options.add(choice.option_id)
            item["groups"] = [
                {**asdict(group), "options": [asdict(option) for index, option in enumerate(group.options)
                                             if index < 12 or option.id in chosen_options],
                 "option_count": len(group.options)}
                for group in catalog.groups if group.id in group_ids
            ]
        elif not args.get("summary"):
            item["text"] = frag.text
        items.append(item)
    if snippet_id and not items:
        raise AppError("NOT_FOUND", "未找到组合输入片段。", mutated=False)
    limit = max(1, int(args.get("limit") or len(items) or 1))
    result = {"total": len(items), "items": items[:limit]}
    if args.get("summary") and not snippet_id:
        matching_modules = {item["module"] for item in result["items"]}
        modules = [
            module for module in catalog.modules
            if (not module_filter or module.id == module_filter)
            and (module.id in matching_modules or not query or query in module.name.casefold())
        ][:limit]
        group_ids = {group_id for module in modules for group_id in module.groups}
        groups = [
            group for group in catalog.groups
            if group.id in group_ids or (query and query in group.name.casefold())
        ][:limit * 2]
        result["modules"] = [asdict(module) for module in modules]
        result["groups"] = [
            {**asdict(group), "options": [asdict(option) for option in group.options[:12]],
             "option_count": len(group.options)}
            for group in groups
        ]
    return result


def handle_comp_snippet_create(ctx, args, warnings):
    name = str(args.get("name") or "").strip()
    if not name:
        raise AppError("VALIDATION_ERROR", "片段名称不能为空。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    if args.get("text") is not None:
        fragment = Document.from_raw(str(args["text"]))
    elif args.get("line_index") is not None:
        _, doc, _, _ = store.load_draft(module.id)
        idx = int(args["line_index"])
        if not 0 <= idx < len(doc.nodes):
            raise AppError("INVALID_ARGUMENT", "line_index 超出大纲行数。", mutated=False)
        fragment = template_fragment(doc, idx)
    else:
        raise AppError("INVALID_ARGUMENT", "必须提供 text 或 line_index。", mutated=False)
    templates = dict(store.get("templates", {}))
    tid = new_id()
    templates[tid] = {"name": name, "module": module.id, "fragment": fragment.to_record()}
    store.set("templates", templates)
    ctx.sync_composition_ui()
    return {"created": True, "id": tid, "name": name, "module": module.id, "text": fragment.text}


def handle_comp_snippet_insert(ctx, args, warnings):
    snippet_ids = args.get("snippet_ids") or ([args["snippet_id"]] if args.get("snippet_id") else [])
    if not snippet_ids:
        raise AppError("INVALID_ARGUMENT", "必须提供 snippet_id 或 snippet_ids。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    templates = store.get("templates", {})
    fragments = []
    for sid in snippet_ids:
        entry = templates.get(str(sid))
        if entry is None:
            raise AppError("NOT_FOUND", f"未找到片段：{sid}", mutated=False)
        fragments.append(Document.load(entry["fragment"]))

    rev, doc, _, cursor, spans = store.load_draft_with_candidates(module.id)
    pos = int(args["position"]) if args.get("position") is not None else cursor
    if not 0 <= pos <= len(doc.text):
        raise AppError("INVALID_ARGUMENT", "position 超出正文范围。", mutated=False)
    updated = doc
    for frag in fragments:
        copied = frag.copy_fragment(0, len(frag.text))
        prefix = "\n" if pos > 0 and not updated.text[:pos].endswith("\n") else ""
        updated = updated.insert_fragment(pos, copied, clone=True, prefix=prefix)
        pos += len(prefix) + len(frag.text)
    new_rev = _save_doc_with_revision_check(ctx, store, module.id, args.get("expected_revision"), rev, updated, pos, pos, spans)
    return {"inserted": len(fragments), "module_id": module.id, "revision": new_rev, "text": updated.text}


def handle_comp_snippet_delete(ctx, args, warnings):
    sid = str(args.get("snippet_id") or "").strip()
    if not sid:
        raise AppError("INVALID_ARGUMENT", "snippet_id 不能为空。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    templates = dict(store.get("templates", {})) if store is not None else {}
    if sid not in templates:
        raise AppError("NOT_FOUND", f"未找到片段：{sid}", mutated=False)
    if args.get("dry_run"):
        return {"dry_run": True, "would_delete": {"id": sid, "name": templates[sid].get("name", "")}}
    ctx.require_user_confirmation(
        "comp.snippet.delete",
        args,
        impact_summary=f"将删除组合输入片段“{templates[sid].get('name', '')}”（id={sid}）",
        impact_details={"snippet_id": sid, "name": templates[sid].get("name", "")},
    )
    templates.pop(sid)
    store.set("templates", templates)
    ctx.sync_composition_ui()
    return {"deleted": True, "snippet_id": sid}


def handle_comp_framework_list(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    frameworks = store.get("frameworks", {}) if store is not None else {}
    return {
        "total": len(frameworks),
        "items": [{"id": fid, **data} for fid, data in frameworks.items()],
    }


def handle_comp_framework_save(ctx, args, warnings):
    name = str(args.get("name") or "").strip()
    paths = args.get("paths")
    if not name or not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise AppError("VALIDATION_ERROR", "观察框架需要非空 name 和字符串列表 paths。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    frameworks = dict(store.get("frameworks", {}))
    fid = str(args.get("id") or new_id())
    frameworks[fid] = {"name": name, "paths": paths}
    store.set("frameworks", frameworks)
    ctx.sync_composition_ui()
    return {"saved": True, "id": fid, "name": name, "paths": paths}


def handle_comp_framework_status(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    if store is None:
        raise AppError("NOT_FOUND", "组合输入数据库尚未初始化。", mutated=False)
    catalog = _load_catalog(store)
    module = _find_module(catalog, args.get("module"))
    _, doc, _, _ = store.load_draft(module.id)
    frameworks = store.get("frameworks", {})
    root = int(args.get("root_line", 0))
    if not 0 <= root < len(doc.nodes):
        raise AppError("INVALID_ARGUMENT", "root_line 越界。", mutated=False)
    fid = args.get("framework_id") or doc.nodes[root].observation
    if fid not in frameworks:
        raise AppError("NOT_FOUND", f"未找到观察框架：{fid}", mutated=False)
    rows = [
        {"path": path, "state": state, "matching_lines": list(lines)}
        for path, state, lines in dimension_status(doc, root, frameworks[fid]["paths"])
    ]
    return {"module_id": module.id, "root_line": root, "framework": {"id": fid, **frameworks[fid]}, "dimensions": rows}


def handle_comp_pref_get(ctx, args, warnings):
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    defaults = {
        "recognition": True,
        "observations": True,
        "backup_drafts": False,
        "hover": False,
        "transcribe_new_drafts": True,
        "continuous_suggestions": False,
        "backup_keep": 5,
        "group_favorites": {},
    }
    values = {k: (store.get(k, default) if store is not None else default) for k, default in defaults.items()}
    return {"values": values}


def handle_comp_pref_set(ctx, args, warnings):
    key = str(args.get("key") or "")
    if key not in ALLOWED_PREF_KEYS:
        raise AppError("INVALID_ARGUMENT", f"不支持的组合输入偏好项：{key}", mutated=False)
    val = args.get("value")
    kind = ALLOWED_PREF_KEYS[key]
    if kind == "bool":
        if not isinstance(val, bool):
            raise AppError("VALIDATION_ERROR", f"{key} 必须为布尔值。", mutated=False)
    elif kind == "int":
        if isinstance(val, bool) or not isinstance(val, int) or not 1 <= val <= 100:
            raise AppError("VALIDATION_ERROR", f"{key} 必须为 1-100 的整数。", mutated=False)
    elif kind == "favorites":
        if not isinstance(val, dict):
            raise AppError("VALIDATION_ERROR", "group_favorites 必须为对象。", mutated=False)
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=True)
    store.set(key, val)
    ctx.sync_composition_ui()
    return {"key": key, "value": val}


def handle_comp_backup_list(ctx, args, warnings):
    backups = ctx.get_composition_backups(create_store=False)
    if backups is None:
        return {"directory": ctx.paths.composition_backups_dir, "total": 0, "items": []}
    entries = backups.entries()
    return {
        "directory": str(backups.directory),
        "total": len(entries),
        "items": [{"path": str(path), **meta} for path, meta in entries],
    }


def handle_comp_backup_create(ctx, args, warnings):
    ctx.flush_composition_ui()
    backups = ctx.get_composition_backups(create_store=True)
    name = str(args.get("name") or "CLI 手动备份")
    kind = str(args.get("kind") or "manual")
    include_drafts = bool(args.get("include_drafts", True))
    path = backups.create(name, kind=kind, include_drafts=include_drafts)
    return {"created": path is not None, "path": str(path) if path else None, "include_drafts": include_drafts}


def handle_comp_backup_verify(ctx, args, warnings):
    raw_path = args.get("path")
    if not raw_path:
        raise AppError("INVALID_ARGUMENT", "path 不能为空。", mutated=False)
    from core.composition.backups import Backups
    meta, cfg, lib = Backups.read(Path(str(raw_path)))
    return {
        "valid": True,
        "metadata": meta,
        "record_keys": sorted(cfg["records"].keys()),
        "draft_count": len(cfg["drafts"]),
        "library_bytes": len(lib),
    }


def handle_comp_backup_restore(ctx, args, warnings):
    raw_path = args.get("path")
    if not raw_path:
        raise AppError("INVALID_ARGUMENT", "path 不能为空。", mutated=False)
    backup_path = Path(str(raw_path))
    include_drafts = bool(args.get("include_drafts", False))
    from core.composition.backups import Backups
    meta, cfg, _ = Backups.read(backup_path)
    if args.get("dry_run"):
        return {
            "dry_run": True,
            "path": str(backup_path),
            "include_drafts": include_drafts,
            "metadata": meta,
            "draft_count": len(cfg["drafts"]),
        }
    ctx.require_user_confirmation(
        "comp.backup.restore",
        args,
        impact_summary=f"将从备份“{meta.get('name', backup_path.name)}”覆盖恢复组合输入配置与专用词库（包含草稿={include_drafts}）",
        impact_details={"path": str(backup_path), "include_drafts": include_drafts, "metadata": meta, "draft_count": len(cfg["drafts"])},
    )
    ctx.flush_composition_ui()
    backups = ctx.get_composition_backups(create_store=True)
    restored_meta = backups.restore(backup_path, include_drafts=include_drafts)
    ctx.reload_libraries()
    ctx.sync_composition_ui()
    return {"restored": True, "metadata": restored_meta, "include_drafts": include_drafts}


def handle_comp_recovery_status(ctx, args, warnings):
    store = ctx.get_composition_store(create=False)
    if store is None:
        return {"initialized": False, "pending": False}
    return {"initialized": True, "pending": store.library_pending()}


def handle_comp_recovery_recover(ctx, args, warnings):
    store = ctx.get_composition_store(create=False)
    if store is None:
        return {"status": "uninitialized"}
    status = store.recover_library()
    ctx.reload_libraries()
    ctx.sync_composition_ui()
    return {"status": status}


def handle_comp_recovery_retain_external(ctx, args, warnings):
    store = ctx.get_composition_store(create=False)
    if store is None:
        return {"retained": False}
    ctx.require_user_confirmation(
        "comp.recovery.retain_external",
        args,
        impact_summary="将归档挂起的组合输入词库事务并保留当前外部词库文件版本",
        impact_details={"library_path": str(ctx.paths.composition_library)},
    )
    retained = store.retain_external_library()
    ctx.reload_libraries()
    ctx.sync_composition_ui()
    return {"retained": retained}


def register(dispatcher):
    dispatcher.register(CommandSpec(
        op="comp.recognize",
        summary="预览组合输入正文、外部文本或批量目录的组合词与键值识别结果",
        handler=handle_comp_recognize,
        params_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "待识别文本；省略则识别指定模块正文"},
                "files": {"type": "array", "items": {"type": "string"}, "description": "批量识别文件路径列表"},
                "dir": {"type": "string", "description": "批量识别目录路径（默认递归扫描 *.md）"},
                "glob": {"type": "string", "default": "*.md", "description": "配合 dir 使用的文件通配符"},
                "recursive": {"type": "boolean", "default": True, "description": "是否递归扫描子目录"},
                "module": {"type": "string"},
                "start": {"type": "integer"},
                "end": {"type": "integer"},
                "structured": {"type": "boolean", "default": True},
                "summary_only": {"type": "boolean", "default": False, "description": "仅输出统计与去重词汇总，省略冗长的 all_candidates"},
                "strict_prefix_order": {"type": "boolean", "default": False, "description": "严格要求多前缀按声明顺序排列，乱序降级为待确认"},
                "kv_only": {"type": "boolean", "default": False, "description": "仅识别结构化键值字段并过滤 Markdown 语法噪声"},
                "ignore_markdown": {"type": "boolean", "default": False, "description": "忽略 YAML frontmatter、标题、表格、引用与 HTML 锚点"},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="comp.reload_markdown",
        summary="从 Markdown 文本回载并新建组合输入模块（自动恢复确定组合词）",
        handler=handle_comp_reload_markdown,
        mutating=True,
        params_schema={
            "type": "object",
            "required": ["text"],
            "properties": {"text": {"type": "string"}, "name": {"type": "string"}, "select": {"type": "boolean", "default": True}},
        },
    ))
    dispatcher.register(CommandSpec(op="comp.module.list", summary="列出组合输入全部模块", handler=handle_comp_module_list))
    dispatcher.register(CommandSpec(op="comp.module.get", summary="获取单个模块配置", handler=handle_comp_module_get, params_schema={"type": "object", "properties": {"module": {"type": "string"}}}))
    dispatcher.register(CommandSpec(op="comp.module.create", summary="新建组合输入模块", handler=handle_comp_module_create, mutating=True, params_schema={"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}, "groups": {"type": "array", "items": {"type": "string"}}, "shortcut": {"type": "string"}, "show_observations": {"type": "boolean"}, "scope_limited": {"type": "boolean"}, "select": {"type": "boolean"}}}))
    dispatcher.register(CommandSpec(
        op="comp.module.update",
        summary="更新模块名称、绑定词组或选项",
        handler=handle_comp_module_update,
        mutating=True,
        params_schema={"type": "object", "required": ["module"], "properties": {"module": {"type": "string"}, "name": {"type": "string"}, "groups": {"type": "array", "items": {"type": "string"}}, "shortcut": {"type": "string"}, "show_observations": {"type": "boolean"}, "scope_limited": {"type": "boolean"}}},
    ))
    dispatcher.register(CommandSpec(
        op="comp.module.select",
        summary="切换当前活动组合输入模块",
        handler=handle_comp_module_select,
        mutating=True,
        params_schema={"type": "object", "required": ["module"], "properties": {"module": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="comp.module.delete",
        summary="删除组合输入模块（需人工确认）",
        handler=handle_comp_module_delete,
        mutating=True,
        destructive=True,
        params_schema={"type": "object", "required": ["module"], "properties": {"module": {"type": "string"}, "dry_run": {"type": "boolean"}, "yes": {"type": "boolean"}}},
    ))

    dispatcher.register(CommandSpec(op="comp.group.list", summary="列出全部组合输入词组", handler=handle_comp_group_list))
    dispatcher.register(CommandSpec(
        op="comp.group.get",
        summary="获取单个词组及全部选项",
        handler=handle_comp_group_get,
        params_schema={"type": "object", "required": ["group"], "properties": {"group": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="comp.group.create",
        summary="新建组合输入词组（普通/时间戳/数值）",
        handler=handle_comp_group_create,
        mutating=True,
        params_schema={"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}, "kind": {"type": "string", "enum": ["ordinary", "timestamp", "number"]}, "prefixes": {"type": "array", "items": {"type": "string"}}, "suffixes": {"type": "array", "items": {"type": "string"}}, "numeric": {"type": "object"}}},
    ))
    dispatcher.register(CommandSpec(
        op="comp.group.update",
        summary="更新词组名称、前后缀关联或数值规则",
        handler=handle_comp_group_update,
        mutating=True,
        params_schema={"type": "object", "required": ["group"], "properties": {"group": {"type": "string"}, "name": {"type": "string"}, "prefixes": {"type": "array", "items": {"type": "string"}}, "suffixes": {"type": "array", "items": {"type": "string"}}, "numeric": {"type": "object"}}},
    ))
    dispatcher.register(CommandSpec(
        op="comp.group.delete",
        summary="删除组合输入词组（需人工确认）",
        handler=handle_comp_group_delete,
        mutating=True,
        destructive=True,
        params_schema={"type": "object", "required": ["group"], "properties": {"group": {"type": "string"}, "dry_run": {"type": "boolean"}, "yes": {"type": "boolean"}}},
    ))

    dispatcher.register(CommandSpec(
        op="comp.option.add",
        summary="向词组添加词汇或分类并同步专用词库",
        handler=handle_comp_option_add,
        mutating=True,
        params_schema={
            "type": "object",
            "required": ["group", "text"],
            "properties": {
                "group": {"type": "string"},
                "text": {"type": "string"},
                "parent": {"type": "string"},
                "category": {"type": "boolean", "default": False},
                "definition": {"type": "string"},
                "criteria": {"type": "string"},
                "explanation": {"type": "string"},
                "counterexample": {"type": "string"},
                "pattern": {"type": "string"},
                "publish_to_library": {"type": "boolean", "default": True},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="comp.option.update",
        summary="更新词组内指定词汇或分类的文本、父级分类或说明字段",
        handler=handle_comp_option_update,
        mutating=True,
        params_schema={
            "type": "object",
            "required": ["group", "option_id"],
            "properties": {
                "group": {"type": "string"},
                "option_id": {"type": "string"},
                "text": {"type": "string"},
                "parent": {"type": "string"},
                "category": {"type": "boolean"},
                "definition": {"type": "string"},
                "criteria": {"type": "string"},
                "explanation": {"type": "string"},
                "counterexample": {"type": "string"},
                "pattern": {"type": "string"},
                "publish_to_library": {"type": "boolean", "default": True},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="comp.option.batch_add",
        summary="批量向词组添加多个词汇或分类并在末尾统一原子发布专用词库",
        handler=handle_comp_option_batch_add,
        mutating=True,
        params_schema={
            "type": "object",
            "required": ["group", "options"],
            "properties": {
                "group": {"type": "string"},
                "options": {"type": "array", "description": "字符串或选项对象列表"},
                "skip_duplicates": {"type": "boolean", "default": False},
                "publish_to_library": {"type": "boolean", "default": True},
                "dry_run": {"type": "boolean", "default": False},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="comp.option.delete",
        summary="删除词组选项（需人工确认）",
        handler=handle_comp_option_delete,
        mutating=True,
        destructive=True,
        params_schema={"type": "object", "required": ["group", "option_id"], "properties": {"group": {"type": "string"}, "option_id": {"type": "string"}, "dry_run": {"type": "boolean"}, "yes": {"type": "boolean"}}},
    ))
    dispatcher.register(CommandSpec(
        op="comp.catalog.apply",
        summary="声明式幂等应用词组、选项与模块清单（支持 --dry-run 差异预览与整包原子校验）",
        handler=handle_comp_catalog_apply,
        mutating=True,
        params_schema={
            "type": "object",
            "properties": {
                "manifest": {"type": "object", "description": "包含 groups / modules / selected_module 的清单对象"},
                "groups": {"type": "array"},
                "modules": {"type": "array"},
                "selected_module": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
                "prune": {"type": "boolean", "default": False, "description": "是否删除清单外的词组/选项/模块（需人工确认）"},
                "publish_to_library": {"type": "boolean", "default": True},
                "yes": {"type": "boolean", "default": False},
            },
        },
    ))

    dispatcher.register(CommandSpec(op="comp.doc.get", summary="获取模块正文、大纲节点、组合词 Token 与版本号", handler=handle_comp_doc_get, params_schema={"type": "object", "properties": {"module": {"type": "string"}}}))
    dispatcher.register(CommandSpec(op="comp.doc.set", summary="整篇写入模块正文（支持 expected_revision 乐观锁）", handler=handle_comp_doc_set, mutating=True, params_schema={"type": "object", "required": ["text"], "properties": {"module": {"type": "string"}, "text": {"type": "string"}, "expected_revision": {"type": "integer"}, "auto_recognize": {"type": "boolean"}, "cursor": {"type": "integer"}}}))
    dispatcher.register(CommandSpec(op="comp.doc.splice", summary="按区间替换模块正文内容", handler=handle_comp_doc_splice, mutating=True, params_schema={"type": "object", "properties": {"module": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}, "text": {"type": "string"}, "expected_revision": {"type": "integer"}}}))
    dispatcher.register(CommandSpec(op="comp.doc.insert_token", summary="在模块正文插入结构化组合词（前缀+主词+后缀）", handler=handle_comp_doc_insert_token, mutating=True, params_schema={"type": "object", "required": ["main"], "properties": {"module": {"type": "string"}, "main": {}, "prefixes": {"type": "array"}, "suffixes": {"type": "array"}, "position": {"type": "integer"}, "expected_revision": {"type": "integer"}}}))
    dispatcher.register(CommandSpec(op="comp.doc.update_token", summary="修改已有组合词的前缀、主词或后缀", handler=handle_comp_doc_update_token, mutating=True, params_schema={"type": "object", "required": ["token_id"], "properties": {"token_id": {"type": "string"}, "module": {"type": "string"}, "main": {}, "prefixes": {"type": "array"}, "suffixes": {"type": "array"}, "expected_revision": {"type": "integer"}}}))
    dispatcher.register(CommandSpec(
        op="comp.compose",
        summary="纯内存只读构造组合输入大纲并经原生 Recognizer 逐 token 回检（零草稿副作用）",
        handler=handle_comp_compose,
        mutating=False,
        params_schema={
            "type": "object",
            "properties": {
                "items": {"type": "array", "description": "批量请求项，每项含 id 和有序 nodes 树"},
                "nodes": {"type": "array", "description": "单条快捷入口：有序 nodes 树"},
                "strict_prefix_order": {"type": "boolean", "default": True},
                "indent": {"type": "string", "default": "  "},
                "separator": {"type": "string", "default": "："},
                "field_separator": {"type": "string", "default": " "},
                "module_id": {"type": "string"},
            },
        },
    ))
    dispatcher.register(CommandSpec(op="comp.doc.render", summary="按模板清理与转写规则渲染模块最终文本", handler=handle_comp_doc_render, params_schema={"type": "object", "properties": {"module": {"type": "string"}, "clean_template": {"type": "boolean"}, "apply_transcription": {"type": "boolean"}}}))

    dispatcher.register(CommandSpec(op="comp.snippet.list", summary="列出全部组合输入片段", handler=handle_comp_snippet_list, params_schema={"type": "object", "properties": {"module": {"type": "string"}, "id": {"type": "string"}, "query": {"type": "string"}, "summary": {"type": "boolean"}, "limit": {"type": "integer"}}}))
    dispatcher.register(CommandSpec(op="comp.snippet.create", summary="从文本或大纲分支创建片段", handler=handle_comp_snippet_create, mutating=True, params_schema={"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}, "module": {"type": "string"}, "text": {"type": "string"}, "line_index": {"type": "integer"}}}))
    dispatcher.register(CommandSpec(op="comp.snippet.insert", summary="按顺序将一个或多个片段插入模块正文", handler=handle_comp_snippet_insert, mutating=True, params_schema={"type": "object", "properties": {"snippet_id": {"type": "string"}, "snippet_ids": {"type": "array", "items": {"type": "string"}}, "module": {"type": "string"}, "position": {"type": "integer"}, "expected_revision": {"type": "integer"}}}))
    dispatcher.register(CommandSpec(op="comp.snippet.delete", summary="删除片段（需人工确认）", handler=handle_comp_snippet_delete, mutating=True, destructive=True, params_schema={"type": "object", "required": ["snippet_id"], "properties": {"snippet_id": {"type": "string"}, "dry_run": {"type": "boolean"}, "yes": {"type": "boolean"}}}))

    dispatcher.register(CommandSpec(op="comp.framework.list", summary="列出全部观察框架", handler=handle_comp_framework_list))
    dispatcher.register(CommandSpec(op="comp.framework.save", summary="新建或更新观察框架", handler=handle_comp_framework_save, mutating=True, params_schema={"type": "object", "required": ["name", "paths"], "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "paths": {"type": "array", "items": {"type": "string"}}}}))
    dispatcher.register(CommandSpec(op="comp.framework.status", summary="计算模块大纲各观察维度记录状态", handler=handle_comp_framework_status, params_schema={"type": "object", "properties": {"module": {"type": "string"}, "root_line": {"type": "integer"}, "framework_id": {"type": "string"}}}))

    dispatcher.register(CommandSpec(op="comp.pref.get", summary="获取组合输入偏好设置", handler=handle_comp_pref_get))
    dispatcher.register(CommandSpec(op="comp.pref.set", summary="设置组合输入偏好项", handler=handle_comp_pref_set, mutating=True, params_schema={"type": "object", "required": ["key", "value"], "properties": {"key": {"type": "string"}, "value": {}}}))

    dispatcher.register(CommandSpec(op="comp.backup.list", summary="列出组合输入备份文件", handler=handle_comp_backup_list))
    dispatcher.register(CommandSpec(op="comp.backup.create", summary="创建组合输入便携备份包", handler=handle_comp_backup_create, mutating=True, params_schema={"type": "object", "properties": {"name": {"type": "string"}, "kind": {"type": "string"}, "include_drafts": {"type": "boolean"}}}))
    dispatcher.register(CommandSpec(op="comp.backup.verify", summary="校验组合输入备份包完整性", handler=handle_comp_backup_verify, params_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}}))
    dispatcher.register(CommandSpec(op="comp.backup.restore", summary="恢复组合输入备份（自动建保护快照，需人工确认）", handler=handle_comp_backup_restore, mutating=True, destructive=True, params_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}, "include_drafts": {"type": "boolean"}, "dry_run": {"type": "boolean"}, "yes": {"type": "boolean"}}}))

    dispatcher.register(CommandSpec(op="comp.recovery.status", summary="检查组合输入专用词库是否存在待恢复事务", handler=handle_comp_recovery_status))
    dispatcher.register(CommandSpec(op="comp.recovery.recover", summary="尝试恢复未完成的组合输入词库事务", handler=handle_comp_recovery_recover, mutating=True))
    dispatcher.register(CommandSpec(op="comp.recovery.retain_external", summary="归档挂起事务并保留外部词库版本（需人工确认）", handler=handle_comp_recovery_retain_external, mutating=True, destructive=True, params_schema={"type": "object", "properties": {"yes": {"type": "boolean"}}}))
