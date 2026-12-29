"""Authoritative MCP disambiguation metadata builder.

Produces ``data["select_param"]`` and per-candidate ``label`` / ``value`` / ``args``
conforming to the generic MCP selection contract (consumed by ``xiaozhi-esp32-server``
``core/utils/ui_selector.py``).

Single-chokepoint invariants enforced atomically before emitting executable metadata:
1. Never emit ``select_param`` / ``value`` / ``args`` when ``awaiting_confirm`` is
   not ``None``, ``say_kind != "ask"``, or ``executed`` is not literal ``False``.
2. Every key in ``cand["args"]`` must be declared in the tool's MCP schema and
   UTF-8 encodable (rejecting lone surrogates such as ``\\ud800``).
3. Executable string identifiers (``location``, ``variant``, ``batch_no``,
   ``product_name``, ``text``) are NEVER silently stripped: any leading/trailing
   whitespace causes fail-closed suppression so replay cannot hit a sibling target.
4. Whenever both ``value`` and ``args`` are present, ``select_param`` is non-empty,
   ``select_param in args``, and ``value == args[select_param]`` (exact type & value).
5. Never emit an ``args[k]`` that conflicts with a present ``caller_args[k]`` (including
   empty string ``""``) unless ``k == select_param``; reject blank identifier keys in
   ``caller_args`` for ``k != select_param``.
6. Never silently drop a displayed concrete ``variant`` (including singleton
   ``extra.variants`` when no caller ``variant`` was supplied) or ``material_id``;
   reject mixed-ID candidate sets on ID-capable providers and never fall back to
   ``product_name`` when ``caller_args`` already carries ``material_id``.
7. Final merged execution arguments (``caller_args | cand["args"]``) AND final
   display labels must be pairwise distinct across all candidates (when ``len > 1``),
   even on normal-sized frames.
"""

from __future__ import annotations

import json
from typing import Any

_STRICT_IDENTIFIER_KEYS = frozenset({"material_id", "variant", "location", "batch_no"})


def _is_valid_int_id(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val > 0


def _display_str(val: Any) -> str:
    """Display-only trimmed text (never used to build executable identifier args)."""
    return val.strip() if isinstance(val, str) and val.strip() else ""


def _exact_identifier(val: Any) -> str | None:
    """Validate an executable string identifier WITHOUT silently stripping whitespace (M-05).

    Returns the exact original string when non-empty and free of leading/trailing whitespace;
    returns ``None`` (fail-closed) when missing, non-string, blank, or surrounded by whitespace.
    """
    if not isinstance(val, str) or not val or not val.strip():
        return None
    if val != val.strip():
        return None
    return val


def _caller_conflicts(caller_args: dict[str, Any], key: str, value: Any) -> bool:
    """Mirror xiaozhi ui_selector conflict rules: any present non-None value (including '')
    that differs from ``value`` is a conflict for non-selected parameters."""
    if key not in caller_args:
        return False
    existing = caller_args[key]
    if existing is None:
        return False
    if isinstance(existing, bool) or isinstance(value, bool):
        return type(existing) is not type(value) or existing != value
    return existing != value


def _compact_distinct_texts(raw_texts: list[str], max_len: int = 96) -> list[str]:
    """Shorten long texts while preserving distinguishing regions (head+tail / diff window)."""
    def _head_tail(s: str) -> str:
        if len(s) <= max_len:
            return s
        head = min(16, max_len // 3)
        tail = max_len - head - 1
        return s[:head] + "…" + s[-tail:]

    out = [_head_tail(s) for s in raw_texts]
    groups: dict[str, list[int]] = {}
    for idx, val in enumerate(out):
        if raw_texts[idx]:
            groups.setdefault(val, []).append(idx)
    for idxs in groups.values():
        if len(idxs) < 2 or len({raw_texts[i] for i in idxs}) < 2:
            continue
        strs = [raw_texts[i] for i in idxs]
        cp = 0
        min_l = min(len(s) for s in strs)
        while cp < min_l and len({s[cp] for s in strs}) == 1:
            cp += 1
        start = max(0, cp - 4)
        win = max(8, max_len - 2)
        for i in idxs:
            s = raw_texts[i]
            seg = s[start : start + win]
            prefix_ell = "…" if start > 0 else ""
            suffix_ell = "…" if (start + win) < len(s) else ""
            out[i] = f"{prefix_ell}{seg}{suffix_ell}"[:max_len]
    return out


def format_candidate_label(
    entry: dict[str, Any],
    *,
    include_sku_with_spec: bool = False,
    operation: str = "",
    error: str = "",
    raw_extra: dict[str, Any] | None = None,
    spec_override: str | None = None,
    variant_summary_only: bool = False,
) -> str:
    """Build a concise, human-readable label for screen/voice selection options."""
    name = _display_str(entry.get("name"))
    spec = _display_str(spec_override) if spec_override is not None else _display_str(entry.get("spec"))
    sku = _display_str(entry.get("sku"))

    if operation == "query_batch" or error == "ambiguous_batch":
        raw_bno = (raw_extra or {}).get("batch_no")
        batch_no = _display_str(raw_bno if raw_bno is not None else entry.get("batch_no")) or name
        mat_name = _display_str((raw_extra or {}).get("material_name"))
        loc = _display_str((raw_extra or {}).get("location") or entry.get("location"))
        details = [p for p in (mat_name, spec, loc) if p and p != batch_no]
        if details:
            return f"{batch_no}（{'，'.join(details)}）"
        return batch_no

    if error in ("variant_ambiguous", "location_ambiguous"):
        return spec or name

    # B-03: Material-level selection when caller already provided variant or material has multiple
    # variants -> frame the label explicitly as a material (SKU + existing-spec summary) rather than
    # pretending to select a single concrete variant.
    if variant_summary_only:
        if sku and sku != name and spec:
            return f"{name}（{sku}，现有规格:{spec}）"
        if sku and sku != name:
            return f"{name}（{sku}）"
        if spec:
            return f"{name}（现有规格:{spec}）"
        return name

    if spec and include_sku_with_spec and sku and sku != name:
        return f"{name}（{spec}，{sku}）"
    if spec:
        return f"{name}（{spec}）"
    if sku and sku != name:
        return f"{name}（{sku}）"
    return name


def _canonical_args_key(args: dict[str, Any]) -> str | None:
    try:
        dumped = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        dumped.encode("utf-8")
        return dumped
    except (TypeError, ValueError, UnicodeEncodeError):
        return None


def _apply_bindings(
    data: dict[str, Any],
    candidates: list[dict[str, Any]],
    select_param: str,
    bindings: list[tuple[Any, dict[str, Any]]],
    caller_args: dict[str, Any],
) -> bool:
    """Validate ALL presentation, conflict, UTF-8, and post-merge uniqueness invariants
    atomically before mutating ``data`` and ``candidates``."""
    if not select_param or len(bindings) != len(candidates) or not candidates:
        return False

    # 1) Final display labels must be non-empty and pairwise distinct (B-04)
    display_labels: list[str] = []
    for c in candidates:
        lbl = _display_str(c.get("label") or c.get("name"))
        if not lbl:
            return False
        display_labels.append(lbl)
    if len(candidates) > 1 and len(set(display_labels)) < len(display_labels):
        return False

    # 2) Consumer (ui_selector) rejects blank identifier values in base_args for any k != select_param (M-05)
    for bk, bv in caller_args.items():
        if bk == select_param:
            continue
        if bk in _STRICT_IDENTIFIER_KEYS and (
            bv is None or (isinstance(bv, str) and not bv.strip())
        ):
            return False

    # 3) Per-candidate schema/type/UTF-8/conflict check + FINAL MERGED args uniqueness (M-04)
    seen_merged: set[str] = set()
    for val, args in bindings:
        if not isinstance(args, dict) or not args:
            return False
        if select_param not in args:
            return False
        bound_val = args[select_param]
        if isinstance(val, bool) or isinstance(bound_val, bool):
            return False
        if type(val) is not type(bound_val) or val != bound_val:
            return False
        if _canonical_args_key({"value": val, "args": args}) is None:
            return False
        for k, v in args.items():
            if not isinstance(k, str) or not k:
                return False
            if v is None or (isinstance(v, str) and (not v.strip() or v != v.strip())):
                return False
            if k != select_param and _caller_conflicts(caller_args, k, v):
                return False
        merged = {k: v for k, v in caller_args.items() if v is not None}
        merged.update(args)
        merged_key = _canonical_args_key(merged)
        if merged_key is None:
            return False
        if len(bindings) > 1 and merged_key in seen_merged:
            return False
        seen_merged.add(merged_key)

    data["select_param"] = select_param
    for cand, (val, args) in zip(candidates, bindings):
        cand["value"] = val
        cand["args"] = args
    return True


def _extract_concrete_variant_raw(
    raw_extra: dict[str, Any],
    *,
    caller_has_variant: bool,
) -> tuple[bool, str | None, bool]:
    """Classify a candidate's variant metadata (B-03 + M-05).

    Returns ``(has_concrete_variant, exact_raw_variant, is_summary_only)``:
    - Singular ``extra.variant`` non-empty: ALWAYS concrete; exact identifier checked without stripping.
    - Singleton ``extra.variants == [v]`` when caller did NOT pass ``variant``: treated as a
      concrete singleton variant (bound explicitly in ``args`` so ``stock_in``/``stock_out``/``query_stock``
      never diverges from the displayed ``X（v）`` label).
    - ``extra.variants`` with >=2 elements, or when caller already supplied ``variant``: aggregate
      material summary only (``is_summary_only=True``).
    """
    raw_v = raw_extra.get("variant")
    if isinstance(raw_v, str) and raw_v.strip():
        return True, _exact_identifier(raw_v), False

    raw_vs = raw_extra.get("variants")
    if isinstance(raw_vs, list):
        if len(raw_vs) == 1 and isinstance(raw_vs[0], str) and raw_vs[0].strip():
            if not caller_has_variant:
                return True, _exact_identifier(raw_vs[0]), False
            return False, None, True
        non_empty = [v for v in raw_vs if isinstance(v, str) and v.strip()]
        if non_empty:
            return False, None, True
    return False, None, False


def _raw_batch_no_source(c: dict[str, Any], raw: Any, raw_extra: dict[str, Any]) -> Any:
    val = raw_extra.get("batch_no")
    if val is None:
        val = c.get("batch_no")
    if val is None:
        val = raw.get("name") if isinstance(raw, dict) else None
    if val is None:
        val = c.get("name")
    return val


def _raw_location_source(c: dict[str, Any], raw: Any, raw_extra: dict[str, Any]) -> Any:
    val = raw_extra.get("location")
    if val is None:
        val = c.get("location")
    if val is None:
        val = raw.get("name") if isinstance(raw, dict) else None
    if val is None:
        val = c.get("name")
    return val


def _raw_variant_source(c: dict[str, Any], raw: Any, raw_extra: dict[str, Any]) -> Any:
    val = raw_extra.get("variant")
    if val is None:
        val = raw.get("name") if isinstance(raw, dict) else None
    if val is None:
        val = c.get("name")
    return val


def attach_disambiguation_metadata(
    operation: str,
    error: str,
    data: dict[str, Any],
    candidates: list[dict[str, Any]],
    raw_candidates: list[dict[str, Any]],
    *,
    say_kind: str,
    executed: Any,
    awaiting_confirm: Any,
    ctx: dict[str, Any] | None = None,
) -> None:
    """Attach ``label`` on every candidate and authoritative ``select_param`` / ``value`` / ``args``
    when the response is a pure disambiguation ask (never when ``awaiting_confirm`` is not ``None``
    or ``executed`` is not literal ``False``).
    """
    if not candidates:
        return

    ctx = ctx if isinstance(ctx, dict) else {}
    caller_args = ctx.get("caller_args") if isinstance(ctx.get("caller_args"), dict) else {}
    caller_has_variant = caller_args.get("variant") is not None
    supports_material_id = bool(ctx.get("supports_material_id", True))
    supports_variant = bool(ctx.get("supports_variant", True))
    supports_location = bool(ctx.get("supports_location", True))

    raw_slice = [
        raw_candidates[i] if i < len(raw_candidates) else {}
        for i in range(len(candidates))
    ]
    # Build collision-aware specs for labels using the exact ambiguity-specific source (B-01 + B-04)
    raw_spec_texts: list[str] = []
    summary_only_flags: list[bool] = []
    for c, raw in zip(candidates, raw_slice):
        raw_extra = raw.get("extra") if isinstance(raw, dict) and isinstance(raw.get("extra"), dict) else {}
        if error == "location_ambiguous":
            raw_spec_texts.append(_display_str(_raw_location_source(c, raw, raw_extra)))
            summary_only_flags.append(False)
        elif error == "variant_ambiguous":
            raw_spec_texts.append(_display_str(_raw_variant_source(c, raw, raw_extra)))
            summary_only_flags.append(False)
        else:
            has_cv, exact_cv, is_summary = _extract_concrete_variant_raw(
                raw_extra, caller_has_variant=caller_has_variant
            )
            if has_cv:
                raw_v = raw_extra.get("variant")
                if not (isinstance(raw_v, str) and raw_v.strip()):
                    vs = [v for v in (raw_extra.get("variants") or []) if isinstance(v, str) and v.strip()]
                    raw_v = vs[0] if vs else ""
                raw_spec_texts.append(_display_str(raw_v))
            else:
                raw_spec_texts.append(_display_str(c.get("spec")))
            summary_only_flags.append(is_summary and caller_has_variant)
    compact_specs = _compact_distinct_texts(raw_spec_texts, max_len=120)

    name_spec_counts: dict[tuple[str, str], int] = {}
    for c, sp in zip(candidates, compact_specs):
        key = (str(c.get("name") or ""), sp)
        name_spec_counts[key] = name_spec_counts.get(key, 0) + 1
    for c, raw, sp, is_summary in zip(candidates, raw_slice, compact_specs, summary_only_flags):
        raw_extra = raw.get("extra") if isinstance(raw, dict) and isinstance(raw.get("extra"), dict) else {}
        key = (str(c.get("name") or ""), sp)
        c["label"] = format_candidate_label(
            c,
            include_sku_with_spec=name_spec_counts.get(key, 0) > 1,
            operation=operation,
            error=error,
            raw_extra=raw_extra,
            spec_override=sp,
            variant_summary_only=is_summary,
        )

    # Hard guard: never attach auto-executable selection bindings on non-ask, executed!=False,
    # or awaiting_confirm!=None responses (B-01 + B-03 + M-02 + awaiting_confirm contract).
    if say_kind != "ask" or executed is not False or awaiting_confirm is not None:
        return

    # 1. Batch disambiguation (`query_batch` -> `batch_no`)
    if operation == "query_batch" and error == "ambiguous_batch":
        bindings = []
        for c, raw in zip(candidates, raw_slice):
            raw_extra = raw.get("extra") if isinstance(raw, dict) and isinstance(raw.get("extra"), dict) else {}
            bno = _exact_identifier(_raw_batch_no_source(c, raw, raw_extra))
            if bno is None:
                return
            bindings.append((bno, {"batch_no": bno}))
        _apply_bindings(data, candidates, "batch_no", bindings, caller_args)
        return

    # 2. Location disambiguation (`stock_out` -> `location`)
    if operation == "stock_out" and error == "location_ambiguous":
        if not supports_location:
            return
        bindings = []
        for c, raw in zip(candidates, raw_slice):
            raw_extra = raw.get("extra") if isinstance(raw, dict) and isinstance(raw.get("extra"), dict) else {}
            loc = _exact_identifier(_raw_location_source(c, raw, raw_extra))
            if loc is None:
                return
            bindings.append((loc, {"location": loc}))
        _apply_bindings(data, candidates, "location", bindings, caller_args)
        return

    # 3. Variant disambiguation (`stock_out` / `stock_in` without awaiting_confirm -> `variant`)
    if operation in ("stock_out", "stock_in") and error == "variant_ambiguous":
        if not supports_variant:
            return
        bindings = []
        for c, raw in zip(candidates, raw_slice):
            raw_extra = raw.get("extra") if isinstance(raw, dict) and isinstance(raw.get("extra"), dict) else {}
            var = _exact_identifier(_raw_variant_source(c, raw, raw_extra))
            if var is None:
                return
            bindings.append((var, {"variant": var}))
        _apply_bindings(data, candidates, "variant", bindings, caller_args)
        return

    # 4. Name resolution (`resolve_name` -> `text`)
    if operation == "resolve_name":
        raw_items = []
        for c, raw in zip(candidates, raw_slice):
            raw_extra = raw.get("extra") if isinstance(raw, dict) and isinstance(raw.get("extra"), dict) else {}
            raw_sku = raw_extra.get("sku") if raw_extra.get("sku") is not None else c.get("sku")
            raw_name = raw_extra.get("canonical_name") if raw_extra.get("canonical_name") is not None else c.get("name")
            sku = _exact_identifier(raw_sku) if (isinstance(raw_sku, str) and raw_sku.strip()) else ""
            if isinstance(raw_sku, str) and raw_sku.strip() and sku is None:
                return
            name = _exact_identifier(raw_name) if (isinstance(raw_name, str) and raw_name.strip()) else ""
            if isinstance(raw_name, str) and raw_name.strip() and name is None:
                return
            # R5-m-01: Reuse _extract_concrete_variant_raw so singleton extra.variants matches displayed label.
            has_cv, exact_cv, _ = _extract_concrete_variant_raw(
                raw_extra, caller_has_variant=False
            )
            if has_cv and exact_cv is None:
                return
            cv = exact_cv or ""
            raw_items.append((sku or "", name or "", cv))
        name_var_counts: dict[tuple[str, str], int] = {}
        for _, name, cv in raw_items:
            name_var_counts[(name, cv)] = name_var_counts.get((name, cv), 0) + 1
        bindings = []
        for sku, name, cv in raw_items:
            if cv and name and name_var_counts.get((name, cv), 0) == 1:
                target = f"{name} {cv}"
            elif sku:
                target = sku
            elif cv and name:
                target = f"{name} {cv}"
            else:
                target = name
            if not target:
                return
            bindings.append((target, {"text": target}))
        _apply_bindings(data, candidates, "text", bindings, caller_args)
        return

    # 5. Material disambiguation (`query_stock`, `stock_in`, `stock_out`)
    # R5-M-01: Require an explicitly supported material-disambiguation error code;
    # unsupported operation/error pairs (e.g. stock_in + location_ambiguous) stay display-only.
    if operation in ("stock_in", "stock_out"):
        if error != "ambiguous_name":
            return
    elif operation == "query_stock":
        if not (
            error in ("", "ambiguous_name")
            or (error.startswith("名称 ") and error.endswith("不够明确"))
        ):
            return
    else:
        return

    parsed: list[tuple[int | None, bool, str | None, str | None, str | None]] = []
    any_raw_eid_present = False
    for c, raw in zip(candidates, raw_slice):
        raw_extra = raw.get("extra") if isinstance(raw, dict) and isinstance(raw.get("extra"), dict) else {}
        eid = c.get("entity_id")
        if eid is not None:
            any_raw_eid_present = True
        valid_eid = eid if _is_valid_int_id(eid) else None
        has_cv, exact_cv, _ = _extract_concrete_variant_raw(
            raw_extra, caller_has_variant=caller_has_variant
        )
        # M-05: If candidate carries a concrete variant with leading/trailing whitespace, fail closed.
        if has_cv and exact_cv is None:
            return
        raw_sku = raw_extra.get("sku") if raw_extra.get("sku") is not None else c.get("sku")
        raw_name = raw_extra.get("canonical_name") if raw_extra.get("canonical_name") is not None else c.get("name")
        parsed.append((valid_eid, has_cv, exact_cv, raw_sku, raw_name))

    all_have_eid = all(eid is not None for eid, _, _, _, _ in parsed)
    any_concrete_var = any(has_cv for _, has_cv, _, _, _ in parsed)
    all_have_concrete_var = all(has_cv for _, has_cv, _, _, _ in parsed)
    distinct_eids = {eid for eid, _, _, _, _ in parsed if eid is not None}

    # B-02: Never silently omit a displayed concrete variant when the provider does not support `variant`.
    if any_concrete_var and not supports_variant:
        return

    # 5a. Authoritative `material_id` (+ mandatory concrete `variant` when displayed) for ID-capable providers.
    if supports_material_id:
        if all_have_eid:
            any_var_conflict = any(
                _caller_conflicts(caller_args, "variant", cv)
                for _, has_cv, cv, _, _ in parsed
                if has_cv and cv is not None
            )
            if all_have_concrete_var and (len(distinct_eids) == 1 or any_var_conflict):
                bindings = [
                    (cv, {"material_id": eid, "variant": cv})
                    for eid, _, cv, _, _ in parsed
                ]
                if _apply_bindings(data, candidates, "variant", bindings, caller_args):
                    return
                if len(distinct_eids) == 1 or any_var_conflict:
                    return

            bindings = []
            for eid, has_cv, cv, _, _ in parsed:
                args: dict[str, Any] = {"material_id": eid}
                if has_cv and cv is not None:
                    args["variant"] = cv
                bindings.append((eid, args))
            _apply_bindings(data, candidates, "material_id", bindings, caller_args)
            return
        # B-02 (R3): Reject mixed-ID or malformed-ID candidate sets on ID-capable providers;
        # never fall through to product_name and discard authoritative material_id!
        if any_raw_eid_present:
            return

    # 5b. External ERP / non-ID fallback: bind `product_name` using stable `sku` first.
    # B-01 (R2): Never fall back to `product_name` if caller_args already holds a `material_id`.
    if caller_args.get("material_id") is not None:
        return

    bindings = []
    for _, has_cv, cv, raw_sku, raw_name in parsed:
        # M-05: Never silently strip product_name/SKU identifiers
        has_sku = isinstance(raw_sku, str) and bool(raw_sku.strip())
        if has_sku:
            target = _exact_identifier(raw_sku)
        else:
            target = _exact_identifier(raw_name)
        if target is None:
            return
        args = {"product_name": target}
        if has_cv and cv is not None:
            args["variant"] = cv
        bindings.append((target, args))
    _apply_bindings(data, candidates, "product_name", bindings, caller_args)
