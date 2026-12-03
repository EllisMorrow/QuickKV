# -*- coding: utf-8 -*-
"""Full composition mode handlers: modules, groups, options, documents, recognition, snippets, frameworks, backups, recovery."""
from dataclasses import asdict, replace
import os
from pathlib import Path

from app.protocol import AppError, CommandSpec
from core.composition.document import Choice, Document, Node, Token, new_id
from core.composition.groups import Catalog, Group, Module, Numeric, Option, TIMESTAMP_ID
from core.composition.recognition import Recognizer, attach_certain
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
        "interpretations": [
            {
                "main": asdict(interp.main),
                "prefixes": [asdict(c) for c in interp.prefixes],
                "suffixes": [asdict(c) for c in interp.suffixes],
                "suggested_group": interp.suggested_group,
                "requires_confirmation": interp.requires_confirmation,
                "certain": interp.certain,
            }
            for interp in candidate.interpretations
        ],
    }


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
    """Preview composition recognition over raw text or an existing module document."""
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    catalog = _load_catalog(store)
    structured = bool(args.get("structured", True))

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
    candidates = recognizer.scan(doc, bounds=bounds, structured=structured)
    plain_words = _plain_word_set(ctx)
    attached_doc = attach_certain(doc, candidates, plain_words=plain_words)

    existing_ids = {t.id for t in doc.tokens}
    auto_attached = [asdict(t) for t in attached_doc.tokens if t.id not in existing_ids]
    needs_confirmation = [_serialize_candidate(c) for c in candidates if not (c.certain or (c.unassigned_main and c.literal in plain_words))]

    return {
        "module_id": module_id,
        "structured": structured,
        "total_candidates": len(candidates),
        "auto_attached_count": len(auto_attached),
        "auto_attached_tokens": auto_attached,
        "needs_confirmation_count": len(needs_confirmation),
        "needs_confirmation": needs_confirmation,
        "all_candidates": [_serialize_candidate(c) for c in candidates],
    }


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
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    catalog = _load_catalog(store)
    active = store.get("active_session", catalog.selected_module) if store else catalog.selected_module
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
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    catalog = _load_catalog(store)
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
    option = Option(
        text=text,
        parent=str(args.get("parent") or ""),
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
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    templates = store.get("templates", {}) if store is not None else {}
    module_filter = args.get("module")
    items = []
    for tid, payload in templates.items():
        if module_filter and payload.get("module") != module_filter:
            continue
        frag = Document.load(payload["fragment"])
        items.append({
            "id": tid,
            "name": payload.get("name", ""),
            "module": payload.get("module", ""),
            "text": frag.text,
            "token_count": len(frag.tokens),
        })
    return {"total": len(items), "items": items}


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
        summary="预览组合输入正文或外部文本的组合词与键值识别结果",
        handler=handle_comp_recognize,
        params_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "待识别文本；省略则识别指定模块正文"},
                "module": {"type": "string"},
                "start": {"type": "integer"},
                "end": {"type": "integer"},
                "structured": {"type": "boolean", "default": True},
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
    dispatcher.register(CommandSpec(op="comp.module.update", summary="更新模块名称、绑定词组或选项", handler=handle_comp_module_update, mutating=True))
    dispatcher.register(CommandSpec(op="comp.module.select", summary="切换当前活动组合输入模块", handler=handle_comp_module_select, mutating=True))
    dispatcher.register(CommandSpec(op="comp.module.delete", summary="删除组合输入模块（需 --yes）", handler=handle_comp_module_delete, mutating=True, destructive=True))

    dispatcher.register(CommandSpec(op="comp.group.list", summary="列出全部组合输入词组", handler=handle_comp_group_list))
    dispatcher.register(CommandSpec(op="comp.group.get", summary="获取单个词组及全部选项", handler=handle_comp_group_get))
    dispatcher.register(CommandSpec(op="comp.group.create", summary="新建组合输入词组（普通/时间戳/数值）", handler=handle_comp_group_create, mutating=True))
    dispatcher.register(CommandSpec(op="comp.group.update", summary="更新词组名称、前后缀关联或数值规则", handler=handle_comp_group_update, mutating=True))
    dispatcher.register(CommandSpec(op="comp.group.delete", summary="删除组合输入词组（需 --yes）", handler=handle_comp_group_delete, mutating=True, destructive=True))

    dispatcher.register(CommandSpec(op="comp.option.add", summary="向词组添加词汇或分类并同步专用词库", handler=handle_comp_option_add, mutating=True))
    dispatcher.register(CommandSpec(op="comp.option.delete", summary="删除词组选项（需 --yes）", handler=handle_comp_option_delete, mutating=True, destructive=True))

    dispatcher.register(CommandSpec(op="comp.doc.get", summary="获取模块正文、大纲节点、组合词 Token 与版本号", handler=handle_comp_doc_get))
    dispatcher.register(CommandSpec(op="comp.doc.set", summary="整篇写入模块正文（支持 expected_revision 乐观锁）", handler=handle_comp_doc_set, mutating=True))
    dispatcher.register(CommandSpec(op="comp.doc.splice", summary="按区间替换模块正文内容", handler=handle_comp_doc_splice, mutating=True))
    dispatcher.register(CommandSpec(op="comp.doc.insert_token", summary="在模块正文插入结构化组合词（前缀+主词+后缀）", handler=handle_comp_doc_insert_token, mutating=True))
    dispatcher.register(CommandSpec(op="comp.doc.update_token", summary="修改已有组合词的前缀、主词或后缀", handler=handle_comp_doc_update_token, mutating=True))
    dispatcher.register(CommandSpec(op="comp.doc.render", summary="按模板清理与转写规则渲染模块最终文本", handler=handle_comp_doc_render))

    dispatcher.register(CommandSpec(op="comp.snippet.list", summary="列出全部组合输入片段", handler=handle_comp_snippet_list))
    dispatcher.register(CommandSpec(op="comp.snippet.create", summary="从文本或大纲分支创建片段", handler=handle_comp_snippet_create, mutating=True))
    dispatcher.register(CommandSpec(op="comp.snippet.insert", summary="按顺序将一个或多个片段插入模块正文", handler=handle_comp_snippet_insert, mutating=True))
    dispatcher.register(CommandSpec(op="comp.snippet.delete", summary="删除片段（需 --yes）", handler=handle_comp_snippet_delete, mutating=True, destructive=True))

    dispatcher.register(CommandSpec(op="comp.framework.list", summary="列出全部观察框架", handler=handle_comp_framework_list))
    dispatcher.register(CommandSpec(op="comp.framework.save", summary="新建或更新观察框架", handler=handle_comp_framework_save, mutating=True))
    dispatcher.register(CommandSpec(op="comp.framework.status", summary="计算模块大纲各观察维度记录状态", handler=handle_comp_framework_status))

    dispatcher.register(CommandSpec(op="comp.pref.get", summary="获取组合输入偏好设置", handler=handle_comp_pref_get))
    dispatcher.register(CommandSpec(op="comp.pref.set", summary="设置组合输入偏好项", handler=handle_comp_pref_set, mutating=True))

    dispatcher.register(CommandSpec(op="comp.backup.list", summary="列出组合输入备份文件", handler=handle_comp_backup_list))
    dispatcher.register(CommandSpec(op="comp.backup.create", summary="创建组合输入便携备份包", handler=handle_comp_backup_create, mutating=True))
    dispatcher.register(CommandSpec(op="comp.backup.verify", summary="校验组合输入备份包完整性", handler=handle_comp_backup_verify))
    dispatcher.register(CommandSpec(op="comp.backup.restore", summary="恢复组合输入备份（自动建保护快照，需 --yes）", handler=handle_comp_backup_restore, mutating=True, destructive=True))

    dispatcher.register(CommandSpec(op="comp.recovery.status", summary="检查组合输入专用词库是否存在待恢复事务", handler=handle_comp_recovery_status))
    dispatcher.register(CommandSpec(op="comp.recovery.recover", summary="尝试恢复未完成的组合输入词库事务", handler=handle_comp_recovery_recover, mutating=True))
    dispatcher.register(CommandSpec(op="comp.recovery.retain_external", summary="归档挂起事务并保留外部词库版本（需 --yes）", handler=handle_comp_recovery_retain_external, mutating=True, destructive=True))
